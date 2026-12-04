"""每日執行入口。

用法：
  python run.py --market tw          # 下載最新台股資料並重跑全部策略
  python run.py --market us          # 美股
  python run.py --market all         # 兩個都跑
  python run.py --market tw --offline  # 不下載，用 data/ 裡的快取
結果寫到 docs/data/<market>.json，並重新產生 docs/index.html（儀表板）。
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from simtrade import analysis, data, engine, follow, forecast, metrics, regime, strategies, tradecal, universe
from simtrade.broker import Costs

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
TPE = timezone(timedelta(hours=8))
TRADE_WEEKS = 12


def run_market(key: str, cfg: dict, offline: bool = False, long: pd.DataFrame | None = None,
               names: dict | None = None) -> dict:
    m = cfg["markets"][key]
    tradecal.set_holidays(m.get("holidays", []))
    if names is None:
        names = (universe.cached(key) if offline else
                 universe.get(key, m["universe"], extra=[m["benchmark"]]))
    if long is None:
        long = data.load(key) if offline else data.update(key, sorted(names), m["start_date"])
    long = long[long["date"] >= m["start_date"]]
    if names:
        long = long[long["symbol"].isin(names)]
    wide = data.to_wide(long)
    elig = strategies.eligibility(wide, m["universe"].get("min_turnover", 0))
    costs = Costs(etf_prefix=m.get("etfs_prefix"), **m["costs"])
    k = cfg.get("max_positions", 10)
    defaults = {"max_positions": k, **cfg.get("exits", {})}
    mf = cfg.get("market_filter")
    if mf:
        defaults["market_filter"] = {"symbol": m["benchmark"], **mf}

    strats = [("benchmark", strategies.Benchmark(m["benchmark"], label=f"大盤 {m['benchmark']}"))]
    strats += [(name, strategies.build(name, scfg, defaults)) for name, scfg in cfg["strategies"].items()
               if _active(scfg, key)]
    print(f"[{m['name']}] 股票池 {wide['close'].shape[1]} 檔，最新一天可交易 {int(elig.iloc[-1].sum())} 檔")

    reg_state, reg_info = regime.summary(wide["close"][m["benchmark"]], m.get("regime_ma", 200))

    execution = cfg.get("execution", "next_open")

    def package(name, strat, r):
        eq = r["equity"]
        all_weeks, all_rows = weekly(eq, m["initial_cash"], n=10_000)
        fc = forecast.build([x["ret"] for x in all_rows], [w["done"] for w in all_weeks])
        weeks_, wrows = all_weeks[-52:], all_rows[-52:]
        # 保留最近 12 週的交易明細（再多會讓網頁太大、手機開很慢）
        since = weeks_[-TRADE_WEEKS]["start"] if len(weeks_) >= TRADE_WEEKS else (weeks_[0]["start"] if weeks_ else "")
        week_trades = [t for t in r["trades"] if weeks_ and t["date"] >= since]
        return weeks_, dict(
            weekly=wrows, week_trades=week_trades[::-1], forecast=fc,
            key=name, label=strat.label, stats=metrics.summarize(eq, r["trades"]),
            regime=regime.split_returns(eq, reg_state),
            equity=[round(v / m["initial_cash"] * 100, 2) for v in eq],  # 起始 = 100
            positions=r["positions"], cash=r["cash"],
            pending=r["pending"] if execution == "next_open" else [],
            recent_trades=r["trades"][-15:][::-1],
        )

    results, raw = [], {}
    for name, strat in strats:
        r = engine.run(strat, wide, elig, m["initial_cash"], costs, execution=execution,
                       band=cfg.get("rebalance_band", 0.02))
        raw[name] = dict(label=strat.label, equity=r["equity"], weights=r["weights"])
        weeks, pkg = package(name, strat, r)
        results.append(pkg)

    # 組合策略（例如牛熊切換）：依大盤狀態混合幾個策略的持股
    bull_now = _bull_state(wide["close"][m["benchmark"]], m.get("regime_ma", 200))
    for cname, ccfg in cfg.get("combos", {}).items():
        if not _active(ccfg, key):
            continue
        cw = _combo_weights(raw, ccfg, bull_now)
        if cw is None:
            continue
        cs = strategies.Fixed(cw, label=ccfg.get("label", cname))
        cs.rebalance = True  # 子策略的比例會變動，要跟著調整部位
        r = engine.run(cs, wide, elig, m["initial_cash"], costs, execution=execution,
                       band=cfg.get("rebalance_band", 0.02))
        raw[cname] = dict(label=cs.label, equity=r["equity"], weights=r["weights"])
        results.append(package(cname, cs, r)[1])

    # 展望跟單：每週跟隨「下週展望」最好的策略
    follow_log = []
    fcfg = cfg.get("outlook_follow")
    if fcfg:
        fw, follow_log = follow.build_weights(raw, wide["close"].index, fcfg.get("pick", "med"),
                                              exclude=tuple(fcfg.get("exclude", [])))
        params = {k: v for k, v in fcfg.items() if k in ("stop_loss", "take_profit", "entry_dip")}
        fs = strategies.Fixed(fw, label=fcfg.get("label", "展望跟單"), **params)
        r = engine.run(fs, wide, elig, m["initial_cash"], costs, execution=execution)
        weeks, pkg = package("follow", fs, r)
        pkg["follow_log"] = follow_log  # 完整紀錄（約數百筆，很小）
        results.append(pkg)

    # 其他資金分配方式：所有策略各跑一次，只保留每週損益頁需要的資料（網頁才不會太大）
    def light(pkg):
        return {k: pkg[k] for k in ("key", "label", "weekly", "week_trades", "stats")}

    views = {}
    for sz in cfg.get("sizing_views", []):
        if sz == "equal":
            continue
        vraw, vres = {"benchmark": raw["benchmark"]}, [light(results[0])]
        for name, scfg in cfg["strategies"].items():
            if not _active(scfg, key):
                continue
            st = strategies.build(name, {**scfg, "sizing": sz}, defaults)
            r = engine.run(st, wide, elig, m["initial_cash"], costs, execution=execution,
                           band=cfg.get("rebalance_band", 0.02))
            vraw[name] = dict(label=st.label, equity=r["equity"], weights=r["weights"])
            vres.append(light(package(name, st, r)[1]))
        for cname, ccfg in cfg.get("combos", {}).items():
            if not _active(ccfg, key):
                continue
            cw = _combo_weights(vraw, ccfg, bull_now)
            if cw is None:
                continue
            cs = strategies.Fixed(cw, label=ccfg.get("label", cname))
            cs.rebalance = True
            r = engine.run(cs, wide, elig, m["initial_cash"], costs, execution=execution,
                           band=cfg.get("rebalance_band", 0.02))
            vraw[cname] = dict(label=cs.label, equity=r["equity"], weights=r["weights"])
            vres.append(light(package(cname, cs, r)[1]))
        if fcfg:
            fw, _ = follow.build_weights(vraw, wide["close"].index, fcfg.get("pick", "med"),
                                         exclude=tuple(fcfg.get("exclude", [])))
            params = {k: v for k, v in fcfg.items() if k in ("stop_loss", "take_profit", "entry_dip")}
            fs = strategies.Fixed(fw, label=fcfg.get("label", "展望跟單"), **params)
            vres.append(light(package("follow", fs, engine.run(fs, wide, elig, m["initial_cash"], costs,
                                                                execution=execution))[1]))
        views[sz] = vres
        best = max(vres[1:], key=lambda x: x["stats"]["total_return"])
        print(f"[{m['name']}] {sz} 分配：最佳 {best['label']} {best['stats']['total_return']}%")

    out = dict(
        sizing_views=views,
        market=key, name=m["name"], currency=m["currency"], initial_cash=m["initial_cash"],
        start=str(wide["close"].index[0].date()), last_date=str(wide["close"].index[-1].date()),
        **tradecal.schedule(wide["close"].index[-1]),  # 下一交易日、這週是否結束、下次換股決定日、下週交易日
        updated_at=datetime.now(TPE).strftime("%Y-%m-%d %H:%M"),
        dates=[str(d.date()) for d in wide["close"].index],
        universe_size=int(wide["close"].shape[1]), eligible_today=int(elig.iloc[-1].sum()),
        regime=reg_info,
        # 我的模擬倉用：全部股票的最新收盤價與名稱、交易成本設定
        quotes=_quotes(wide["close"], names),
        costs=dict(m["costs"], etf_prefix=m.get("etfs_prefix")),
        follow_cfg=cfg.get("outlook_follow"),
        market_filter=_filter_state(wide["close"], m["benchmark"], mf),
        weeks=weeks, max_positions=k, exits=cfg.get("exits", {}), strategies=results,
        names={s: names.get(s, "") for s in _used_symbols(results, views)},
    )
    out["ai_brief"] = analysis.facts(out)
    out["analysis"] = analysis.generate(out, out["ai_brief"])
    (DOCS / "data").mkdir(parents=True, exist_ok=True)
    (DOCS / "data" / f"{key}.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    best = max(results, key=lambda x: x["stats"]["total_return"])
    print(f"[{m['name']}] 資料到 {out['last_date']}，最佳：{best['label']} {best['stats']['total_return']}%")
    return out


def weekly(eq: pd.Series, initial: float, n: int = 52) -> tuple[list[dict], list[dict]]:
    """把每日淨值切成「週一到週五」，算每週損益金額與報酬率（最近 n 週）。"""
    groups = eq.groupby(eq.index.to_period("W-FRI"))
    weeks, rows, prev = [], [], initial
    for _, g in groups:
        last = float(g.iloc[-1])
        weeks.append(dict(start=str(g.index[0].date()), end=str(g.index[-1].date()), done=True))
        rows.append(dict(pnl=round(last - prev, 2), ret=round((last / prev - 1) * 100, 2) if prev else 0.0))
        prev = last
    if weeks:  # 最後一週如果還沒到該週最後一個交易日，標示為進行中
        weeks[-1]["done"] = tradecal.period_done(eq.index[-1], "W")
    return weeks[-n:], rows[-n:]


def _active(scfg: dict, market: str) -> bool:
    """策略可用 "markets": ["tw"] 限定市場；[] 代表停用；沒寫就兩個市場都跑。"""
    mk = scfg.get("markets")
    return mk is None or market in mk


def _bull_state(bench: pd.Series, ma: int) -> pd.Series:
    """當天收盤後的市況（給組合策略做決定用，不會用到隔天的資料）。"""
    b = bench.ffill()
    line = b.rolling(ma, min_periods=ma).mean()
    state = (b > line) | line.isna()  # 年線還算不出來的初期視為牛市
    # 只在每週最後一個交易日切換，避免大盤在年線附近來回時天天換股
    week_end = tradecal.period_ends(state.index, "W")
    return state.where(week_end).ffill().fillna(True).astype(bool)


def _combo_weights(raw: dict, ccfg: dict, bull: pd.Series) -> pd.DataFrame | None:
    """牛市用 bull 配比、熊市用 bear 配比，把各策略的目標持股加權相加。"""
    need = set(ccfg["bull"]) | set(ccfg["bear"])
    if not need <= set(raw):
        print(f"[警告] 組合 {ccfg.get('label')} 缺少策略 {need - set(raw)}，略過")
        return None
    base = next(iter(raw.values()))["weights"]
    mix = {}
    for side in ("bull", "bear"):
        w = sum(raw[k]["weights"].reindex_like(base).fillna(0.0) * a for k, a in ccfg[side].items())
        mix[side] = w
    mask = bull.reindex(base.index).fillna(True).to_numpy()[:, None]
    return pd.DataFrame(np.where(mask, mix["bull"].to_numpy(), mix["bear"].to_numpy()),
                        index=base.index, columns=base.columns)


def _quotes(close: pd.DataFrame, names: dict) -> dict:
    """最近 10 個交易日內有成交的股票：{代號: [名稱, 最新收盤價]}。"""
    recent = close.iloc[-10:].ffill().iloc[-1]
    return {s: [names.get(s, "") if names.get(s, "") != s else "", round(float(p), 2)]
            for s, p in recent.items() if pd.notna(p)}


def _filter_state(close: pd.DataFrame, bench: str, mf: dict | None) -> dict | None:
    """大盤濾網目前狀態（給儀表板與白話分析）。"""
    if not mf or bench not in close.columns:
        return None
    b = close[bench].ffill()
    ma = b.rolling(mf.get("ma", 20)).mean()
    return dict(ma=mf.get("ma", 20), price=round(float(b.iloc[-1]), 2), ma_value=round(float(ma.iloc[-1]), 2),
                on=bool(b.iloc[-1] > ma.iloc[-1]))


def _used_symbols(results: list[dict], extra_views: dict | None = None) -> set[str]:
    used = set()
    for r in results:
        used |= {p["symbol"] for p in r["positions"]}
        used |= {p["symbol"] for p in r["pending"]}
        used |= {t["symbol"] for t in r["recent_trades"]}
        used |= {t["symbol"] for t in r.get("week_trades", [])}
    for view in (extra_views or {}).values():
        for r in view:
            used |= {t["symbol"] for t in r.get("week_trades", [])}
    return used


def _previous_payload() -> dict:
    """沿用上一版儀表板裡的資料，避免某個市場這次沒跑就從頁面消失。"""
    try:
        html = (DOCS / "index.html").read_text(encoding="utf-8")
        start = html.index("const DATA = ") + len("const DATA = ")
        data, _ = json.JSONDecoder().raw_decode(html[start:])
        return data or {}
    except Exception:
        return {}


def build_dashboard() -> None:
    payload = _previous_payload()
    for f in sorted((DOCS / "data").glob("*.json")):
        payload[f.stem] = json.loads(f.read_text(encoding="utf-8"))
    template = (ROOT / "simtrade" / "dashboard.html").read_text(encoding="utf-8")
    html = template.replace("/*__DATA__*/null", json.dumps(payload, ensure_ascii=False))
    (DOCS / "index.html").write_text(html, encoding="utf-8")
    (DOCS / ".nojekyll").touch()
    # 主畫面圖示（iOS「加入主畫面」、Android 安裝）
    import shutil
    for f in (ROOT / "simtrade" / "assets").glob("*.png"):
        shutil.copy(f, DOCS / f.name)
    (DOCS / "manifest.webmanifest").write_text(json.dumps(dict(
        name="策略模擬倉", short_name="模擬倉", start_url="./", display="standalone",
        background_color="#1e1b4b", theme_color="#1e1b4b",
        icons=[dict(src="icon-192.png", sizes="192x192", type="image/png"),
               dict(src="icon-512.png", sizes="512x512", type="image/png", purpose="any maskable")],
    ), ensure_ascii=False), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--market", default="all", choices=["tw", "us", "all"])
    ap.add_argument("--offline", action="store_true")
    args = ap.parse_args()
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    keys = list(cfg["markets"]) if args.market == "all" else [args.market]
    for k in keys:
        run_market(k, cfg, offline=args.offline)
    build_dashboard()


if __name__ == "__main__":
    main()
