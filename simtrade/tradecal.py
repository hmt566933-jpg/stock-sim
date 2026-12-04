"""交易日曆：週末＋config.json 的休市日（markets.<市場>.holidays）。

用途：判斷「資料最後一天是不是該週（或該月）最後一個交易日」。
以前把資料最後一天一律當成週末，週一到週四收盤後會算出隔天根本不會發生的週換股；
現在只有下一個交易日已經落在下一週時，才算這週結束。

休市日清單要每年補（證交所、NYSE 年底前會公布隔年行事曆）；
颱風假這類臨時休市不在清單裡，最多讓「下一交易日」日期標示錯一天，不影響回測。
"""
from __future__ import annotations

import pandas as pd

_HOLIDAYS: set[pd.Timestamp] = set()


def set_holidays(dates) -> None:
    """設定目前市場的休市日（run.py 每跑一個市場就設定一次）。"""
    global _HOLIDAYS
    _HOLIDAYS = {pd.Timestamp(d).normalize() for d in (dates or [])}


def is_trading(d) -> bool:
    d = pd.Timestamp(d).normalize()
    return d.dayofweek < 5 and d not in _HOLIDAYS


def next_trading(d) -> pd.Timestamp:
    d = pd.Timestamp(d).normalize() + pd.Timedelta(days=1)
    while not is_trading(d):
        d += pd.Timedelta(days=1)
    return d


def period_done(d, freq: str = "W") -> bool:
    """d 是不是這一週（freq="M"：這個月）的最後一個交易日。"""
    d = pd.Timestamp(d)
    return next_trading(d).to_period(freq) != d.to_period(freq)


def period_ends(index: pd.DatetimeIndex, freq: str = "W") -> pd.Series:
    """每天是不是該期間最後一個交易日（布林 Series）。歷史資料看隔天落在哪一期，最後一天看交易日曆。"""
    per = pd.Series(index.to_period(freq), index=index)
    ends = per != per.shift(-1)
    if len(index):
        ends.iloc[-1] = period_done(index[-1], freq)
    return ends


def trading_days(start, end) -> list[pd.Timestamp]:
    return [d for d in pd.date_range(start, end, freq="D") if is_trading(d)]


def schedule(last) -> dict:
    """給儀表板的日期：下一交易日、這週是否已結束、下一次週換股的決定日、下週的交易日。"""
    last = pd.Timestamp(last).normalize()
    nxt = next_trading(last)
    done = period_done(last, "W")
    # 這週還沒結束 → 這週最後一個交易日收盤後換股；已結束 → 換股單就是下一交易日要做的
    if done:
        decide = last
    else:
        decide = last
        while not period_done(decide, "W"):
            decide = next_trading(decide)
    first = next_trading(decide)  # 換股後第一個交易日（＝下週第一個交易日）
    week = [d for d in trading_days(first, first + pd.Timedelta(days=6)) if d.to_period("W") == first.to_period("W")]
    f = lambda d: str(d.date())
    return dict(next_date=f(nxt), week_done=bool(done), rebalance_decide=f(decide),
                next_week=[f(week[0]), f(week[-1])] if week else [f(first), f(first)])
