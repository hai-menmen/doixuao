# ai_engine.py — AI Engine V10 (23 signals + backtest + regime detection)
import random
from collections import Counter
from typing import Optional, List

GLOBAL_HISTORY: List[str] = []


def add_global_result(result: str):
    if result in ("TAI", "XIU"):
        GLOBAL_HISTORY.append(result)
        if len(GLOBAL_HISTORY) > 400:
            del GLOBAL_HISTORY[0]


def set_global_history(items: List[str]):
    GLOBAL_HISTORY.clear()
    valid = [x for x in items if x in ("TAI", "XIU")]
    GLOBAL_HISTORY.extend(valid[-400:])


def get_global_history() -> List[str]:
    return list(GLOBAL_HISTORY)


def _sig_weighted_markov(order: int, decay: float = 0.88):
    def fn(sub: list) -> Optional[str]:
        if len(sub) <= order + 2:
            return None
        key = tuple(sub[-order:])
        w_tai = w_xiu = 0.0
        n = len(sub)
        for i in range(n - order):
            if tuple(sub[i:i + order]) == key:
                age = n - order - i
                w = decay ** age
                if sub[i + order] == "TAI":
                    w_tai += w
                else:
                    w_xiu += w
        total = w_tai + w_xiu
        if total < 1.0:
            return None
        p = w_tai / total
        if p > 0.60:
            return "TAI"
        if p < 0.40:
            return "XIU"
        return None
    return fn


def _sig_streak_follow(sub: list) -> Optional[str]:
    return sub[-1] if len(sub) >= 2 else None


def _sig_streak_break(min_len: int):
    def fn(sub: list) -> Optional[str]:
        if len(sub) < min_len:
            return None
        last = sub[-1]
        s = 1
        for v in reversed(sub[:-1]):
            if v == last:
                s += 1
            else:
                break
        if s < min_len:
            return None
        return "XIU" if last == "TAI" else "TAI"
    return fn


def _sig_double_break(min_len: int):
    def fn(sub: list) -> Optional[str]:
        if len(sub) < min_len + 4:
            return None
        last = sub[-1]
        cur_s = 1
        for v in reversed(sub[:-1]):
            if v == last:
                cur_s += 1
            else:
                break
        if cur_s < min_len:
            return None
        idx = len(sub) - 1 - cur_s
        if idx < 0:
            return None
        prev_val = sub[idx]
        if prev_val == last:
            return None
        prev_s = 1
        for v in reversed(sub[:idx]):
            if v == prev_val:
                prev_s += 1
            else:
                break
        if cur_s <= prev_s:
            return None
        return "XIU" if last == "TAI" else "TAI"
    return fn


def _sig_pattern(order: int):
    def fn(sub: list) -> Optional[str]:
        if len(sub) <= order:
            return None
        key = tuple(sub[-order:])
        c = Counter()
        for i in range(len(sub) - order):
            if tuple(sub[i:i + order]) == key:
                c[sub[i + order]] += 1
        if not c or sum(c.values()) < 3:
            return None
        best = max(c, key=c.get)
        if c[best] / sum(c.values()) < 0.60:
            return None
        return best
    return fn


def _sig_bias(window: int):
    def fn(sub: list) -> Optional[str]:
        if len(sub) < window:
            return None
        rt = Counter(sub[-window:])["TAI"] / window
        if rt > 0.62:
            return "XIU"
        if rt < 0.38:
            return "TAI"
        return None
    return fn


def _sig_local_consistency(window: int = 20):
    def fn(sub: list) -> Optional[str]:
        if len(sub) < window:
            return None
        w = sub[-window:]
        ratio = sum(1 for v in w if v == "TAI") / window
        if ratio > 0.68:
            return "XIU"
        if ratio < 0.32:
            return "TAI"
        return None
    return fn


def _sig_alternation(run_len: int):
    def fn(sub: list) -> Optional[str]:
        if len(sub) < run_len * 4:
            return None
        runs = []
        cv, cl = sub[0], 1
        for v in sub[1:]:
            if v == cv:
                cl += 1
            else:
                runs.append((cv, cl))
                cv, cl = v, 1
        runs.append((cv, cl))
        if len(runs) < 4:
            return None
        last4 = runs[-4:]
        if not all(r[1] == run_len for r in last4[:-1]):
            return None
        cur_val, cur_len = last4[-1]
        return cur_val if cur_len < run_len else ("XIU" if cur_val == "TAI" else "TAI")
    return fn


def _sig_recency(halflife: int):
    def fn(sub: list) -> Optional[str]:
        if len(sub) < halflife * 2:
            return None
        decay = 0.5 ** (1.0 / halflife)
        wt = wx = 0.0
        n = len(sub)
        for i, v in enumerate(sub):
            wd = decay ** (n - i - 1)
            if v == "TAI":
                wt += wd
            else:
                wx += wd
        tot = wt + wx
        if tot <= 0:
            return None
        rt = wt / tot
        if rt > 0.60:
            return "XIU"
        if rt < 0.40:
            return "TAI"
        return None
    return fn


def _sig_switch_rate_short():
    def fn(sub: list) -> Optional[str]:
        if len(sub) < 15:
            return None
        def sr(w):
            return sum(1 for i in range(1, len(w)) if w[i] != w[i - 1]) / max(1, len(w) - 1)
        sr3, sr5, sr10 = sr(sub[-3:]), sr(sub[-5:]), sr(sub[-10:])
        last = sub[-1]
        if sr3 > sr5 > sr10 and sr3 > 0.50 and (sr3 - sr10) > 0.20:
            return "XIU" if last == "TAI" else "TAI"
        if sr3 < 0.30 and sr3 < sr10 - 0.25:
            return last
        return None
    return fn


def _sig_zigzag_persist():
    def fn(sub: list) -> Optional[str]:
        if len(sub) < 8:
            return None
        sr6 = sum(1 for i in range(1, 7) if sub[-i] != sub[-i - 1]) / 6
        if sr6 < 0.65:
            return None
        last = sub[-1]
        return "XIU" if last == "TAI" else "TAI"
    return fn


def _sig_streak_exit():
    def fn(sub: list) -> Optional[str]:
        if len(sub) < 12:
            return None
        runs = []
        cv, cl = sub[0], 1
        for v in sub[1:]:
            if v == cv:
                cl += 1
            else:
                runs.append((cv, cl))
                cv, cl = v, 1
        runs.append((cv, cl))
        if len(runs) < 3:
            return None
        _, prev_len = runs[-2]
        cur_val, cur_len = runs[-1]
        if prev_len >= 4 and cur_len <= 2:
            return cur_val
        if prev_len >= 3 and cur_len >= 3:
            return cur_val
        return None
    return fn


def _sig_momentum_decay(p80_factor: float = 0.80):
    def fn(sub: list) -> Optional[str]:
        if len(sub) < 20:
            return None
        runs = []
        cv, cl = sub[0], 1
        for v in sub[1:]:
            if v == cv:
                cl += 1
            else:
                runs.append(cl)
                cv, cl = v, 1
        runs.append(cl)
        if len(runs) < 6:
            return None
        cur_streak = runs[-1]
        rs = sorted(runs)
        p80 = rs[min(len(rs) - 1, int(len(rs) * p80_factor))]
        if cur_streak <= p80:
            return None
        last = sub[-1]
        return "XIU" if last == "TAI" else "TAI"
    return fn


def _detect_regime(seq: list) -> str:
    if len(seq) < 10:
        return "CHOPPY"
    sr10 = sum(1 for i in range(1, min(11, len(seq))) if seq[-i] != seq[-i - 1]) / min(10, len(seq) - 1)
    streak = 1
    for v in reversed(seq[:-1]):
        if v == seq[-1]:
            streak += 1
        else:
            break
    w20 = seq[-20:] if len(seq) >= 20 else seq
    bias = abs(sum(1 for v in w20 if v == "TAI") / len(w20) - 0.5)
    if streak >= 4:
        return "STREAK"
    if sr10 > 0.72:
        return "ZIGZAG"
    if bias > 0.18:
        return "BIASED"
    return "CHOPPY"


def _backtest_split(seq: list, fn, window: int = 120, cap: int = 200):
    n = len(seq)
    start = max(6, n - window)
    mid = (start + n) // 2

    def _run(s, e):
        hits = total = 0
        for i in range(s, e):
            sub = seq[max(0, i - cap):i]
            p = fn(sub)
            if p is None:
                continue
            total += 1
            if p == seq[i]:
                hits += 1
        return hits, total

    h1, t1 = _run(start, mid)
    h2, t2 = _run(mid, n)
    total = t1 + t2
    if total < 10:
        return None, total, 0.0
    acc = (h1 + h2) / total
    acc1 = h1 / t1 if t1 >= 5 else None
    acc2 = h2 / t2 if t2 >= 5 else None
    consistency = 1.0 if (acc1 and acc2 and acc1 > 0.50 and acc2 > 0.50) else 0.6
    return acc, total, consistency


_SIGNALS = [
    ("WM1", _sig_weighted_markov(1), 2.0),
    ("WM2", _sig_weighted_markov(2), 2.5),
    ("WM3", _sig_weighted_markov(3), 3.0),
    ("SF", _sig_streak_follow, 1.5),
    ("SB3", _sig_streak_break(3), 2.0),
    ("SB5", _sig_streak_break(5), 2.5),
    ("SB7", _sig_streak_break(7), 3.0),
    ("DB4", _sig_double_break(4), 2.8),
    ("DB6", _sig_double_break(6), 3.2),
    ("P3", _sig_pattern(3), 2.0),
    ("P4", _sig_pattern(4), 2.5),
    ("P5", _sig_pattern(5), 3.0),
    ("B10", _sig_bias(10), 1.2),
    ("B20", _sig_bias(20), 1.2),
    ("LC20", _sig_local_consistency(20), 1.3),
    ("ALT1", _sig_alternation(1), 1.8),
    ("ALT2", _sig_alternation(2), 1.8),
    ("RW8", _sig_recency(8), 1.4),
    ("RW16", _sig_recency(16), 1.3),
    ("ZPG", _sig_zigzag_persist(), 2.0),
    ("SEG", _sig_streak_exit(), 2.5),
    ("MDK", _sig_momentum_decay(), 2.2),
    ("SRD", _sig_switch_rate_short(), 2.0),
]


def predict_next(history: Optional[list] = None) -> dict:
    seq = list(history if history is not None else GLOBAL_HISTORY)
    if len(seq) < 8:
        pred = ("TAI" if seq.count("TAI") >= len(seq) / 2 else "XIU") if seq else random.choice(["TAI", "XIU"])
        return {
            "pred": pred, "conf": 51, "p_tai": 0.5,
            "signals": [], "n_active": 0, "regime": "INIT", "consensus": 0.5,
        }

    regime = _detect_regime(seq)
    regime_mult_map = {
        ("STREAK", "SB"): 1.4, ("STREAK", "MDK"): 1.6, ("STREAK", "SF"): 0.5,
        ("ZIGZAG", "ALT"): 1.5, ("ZIGZAG", "ZPG"): 1.6, ("ZIGZAG", "SF"): 0.3,
        ("CHOPPY", "SF"): 0.4, ("BIASED", "B"): 1.5, ("BIASED", "LC"): 1.5,
    }

    def get_mult(tag: str) -> float:
        for (rg, prefix), val in regime_mult_map.items():
            if rg == regime and tag.startswith(prefix):
                return val
        return 1.0

    votes = []
    active_signals = []
    for tag, fn, cap_w in _SIGNALS:
        acc, total, consistency = _backtest_split(seq, fn)
        if acc is None or acc <= 0.50:
            continue
        se = (0.25 / total) ** 0.5
        z = (acc - 0.50) / se
        if z < 2.0:
            continue
        cur = fn(seq)
        if cur is None:
            continue
        sample_conf = min(1.0, total / 20)
        weight = (acc - 0.50) * 2 * cap_w * sample_conf * min(1.0, z / 2.5) * get_mult(tag) * consistency
        if weight <= 0.02:
            continue
        votes.append((1.0 if cur == "TAI" else 0.0, weight))
        active_signals.append(f"{tag}:{acc * 100:.0f}%/{total}")

    if not votes:
        pred = random.choice(["TAI", "XIU"])
        return {
            "pred": pred, "conf": 51, "p_tai": 0.5,
            "signals": [], "n_active": 0, "regime": regime, "consensus": 0.5,
        }

    total_w = sum(w for _, w in votes)
    p_tai = max(0.05, min(0.95, sum(p * w for p, w in votes) / total_w))
    pred = "TAI" if p_tai >= 0.50 else "XIU"
    edge = abs(p_tai - 0.50)
    w_agree = sum(w for p, w in votes if (p >= 0.5) == (p_tai >= 0.5))
    consensus = w_agree / total_w
    conf = int(51 + min(edge / 0.35, 1.0) * 37)
    return {
        "pred": pred,
        "conf": conf,
        "p_tai": round(p_tai, 3),
        "n_active": len(votes),
        "signals": active_signals[:8],
        "regime": regime,
        "consensus": round(consensus, 2),
    }
