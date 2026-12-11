# -*- coding: utf-8 -*-
"""DIAG 用的纯统计函数（仅标准库）。

不依赖 scipy：t 分布 CDF 用正则化不完全 Beta 函数实现，
p 值校正实现 Holm / BH，敏感性分析在调用方完成。

所有函数接受普通 Python 数值，返回 dict 或 float，便于测试与复用。
"""

from __future__ import annotations

import math
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def stdev(values: Sequence[float]) -> float:
    """样本标准差（n-1）；n<2 时返回 0。"""
    if len(values) < 2:
        return 0.0
    mu = mean(values)
    return math.sqrt(sum((v - mu) ** 2 for v in values) / (len(values) - 1))


def median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def quantile(values: Sequence[float], q: float) -> float:
    """线性插值分位数（q ∈ [0, 1]）。"""
    if not values:
        return 0.0
    if q <= 0:
        return min(values)
    if q >= 1:
        return max(values)
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    low = int(math.floor(pos))
    high = int(math.ceil(pos))
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def iqr(values: Sequence[float]) -> float:
    return quantile(values, 0.75) - quantile(values, 0.25)


def describe(values: Sequence[float]) -> Dict[str, float]:
    return {
        "n": float(len(values)),
        "mean": mean(values),
        "std": stdev(values),
        "median": median(values),
        "q1": quantile(values, 0.25),
        "q3": quantile(values, 0.75),
        "iqr": iqr(values),
        "min": min(values) if values else 0.0,
        "max": max(values) if values else 0.0,
    }


def cohen_dz(diffs: Sequence[float]) -> float:
    """配对差异的标准化效应量。"""
    sd = stdev(diffs)
    return mean(diffs) / sd if sd else 0.0


def _betacf(a: float, b: float, x: float) -> float:
    """正则化不完全 Beta 函数的连分式（Lentz 算法）。"""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, 400):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1.0 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-12:
            break
    return h


def betai(a: float, b: float, x: float) -> float:
    """正则化不完全 Beta 函数 I_x(a, b)。"""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_bt = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log1p(-x)
    )
    bt = math.exp(log_bt)
    if x < (a + 1.0) / (a + b + 2.0):
        return bt * _betacf(a, b, x) / a
    return 1.0 - bt * _betacf(b, a, 1.0 - x) / b


def t_cdf(t: float, df: float) -> float:
    """Student t 分布的 CDF。"""
    if df <= 0:
        return float("nan")
    x = df / (df + t * t)
    tail = 0.5 * betai(df / 2.0, 0.5, x)
    return 1.0 - tail if t > 0 else tail


def t_two_sided_p(t: float, df: float) -> float:
    if df <= 0 or math.isnan(t):
        return 1.0
    return min(1.0, 2.0 * (1.0 - t_cdf(abs(t), df)))


def t_critical(df: float, alpha: float = 0.05) -> float:
    """双侧 t 临界值，用二分法求逆 CDF。"""
    target = 1.0 - alpha / 2.0
    low, high = 0.0, 100.0
    for _ in range(120):
        mid = (low + high) / 2.0
        if t_cdf(mid, df) < target:
            low = mid
        else:
            high = mid
    return (low + high) / 2.0


def paired_t_test(diffs: Sequence[float], alpha: float = 0.05, alternative: str = "two-sided",
                  confidence_level: float | None = None) -> Dict[str, object]:
    """配对 t 检验；n<2 或方差为 0 时返回不可用标记。"""
    n = len(diffs)
    mu = mean(diffs)
    sd = stdev(diffs)
    # 浮点噪声（例如 1e-16）应视为零方差，否则 t 统计量会爆炸。
    if n < 2 or sd <= max(1e-12, abs(mu) * 1e-12):
        return {
            "test": "paired t-test",
            "n": n,
            "mean_diff": mu,
            "sd_diff": sd,
            "t": None,
            "df": None,
            "p_value": None,
            "ci95": None,
            "effect_size": None,
            "usable": False,
            "reason": "n<2 or zero variance",
        }
    se = sd / math.sqrt(n)
    t = mu / se
    df = n - 1
    confidence_level = 1 - alpha if confidence_level is None else confidence_level
    if confidence_level <= 0 or confidence_level >= 1:
        raise ValueError("confidence_level must be between 0 and 1")
    crit = t_critical(df, 1 - confidence_level)
    interval = [mu - crit * se, mu + crit * se]
    if alternative == "greater":
        p_value = 1.0 - t_cdf(t, df)
    elif alternative == "less":
        p_value = t_cdf(t, df)
    elif alternative == "two-sided":
        p_value = t_two_sided_p(t, df)
    else:
        raise ValueError("alternative must be two-sided, greater, or less")
    return {
        "test": "paired t-test",
        "n": n,
        "mean_diff": mu,
        "sd_diff": sd,
        "se": se,
        "t": t,
        "df": df,
        "p_value": p_value,
        "confidence_interval": interval,
        "ci95": interval if confidence_level == 0.95 else None,
        "confidence_level": confidence_level,
        "alternative": alternative,
        "effect_size": cohen_dz(diffs),
        "usable": True,
        "reason": "",
    }


def signed_rank_test(differences: Sequence[float], alternative: str) -> dict:
    """按登记方向检验配对改变量，并返回秩二列相关效应量。"""
    from scipy.stats import rankdata, wilcoxon

    nonzero = [v for v in differences if v]
    if not nonzero:
        return {"test": "wilcoxon_signed_rank", "p_value": 1.0, "rank_biserial": 0.0, "usable": False}
    ranks = rankdata([abs(v) for v in nonzero])
    positive = sum(rank for rank, value in zip(ranks, nonzero) if value > 0)
    return {"test": "wilcoxon_signed_rank", "usable": True,
            "p_value": float(wilcoxon(differences, alternative=alternative, method="auto").pvalue),
            "rank_biserial": float(2 * positive / sum(ranks) - 1)}


def sign_test(diffs: Sequence[float], alternative: str = "two-sided") -> Dict[str, object]:
    """按预先登记的方向执行精确符号检验。"""
    nonzero = [d for d in diffs if d != 0]
    n = len(nonzero)
    if n == 0:
        return {"test": "sign test", "n": 0, "positive": 0, "p_value": 1.0, "usable": False}
    positive = sum(1 for d in nonzero if d > 0)
    lower = sum(math.comb(n, i) for i in range(positive + 1)) / (2 ** n)
    upper = sum(math.comb(n, i) for i in range(positive, n + 1)) / (2 ** n)
    if alternative == "greater":
        p_value = upper
    elif alternative == "less":
        p_value = lower
    elif alternative == "two-sided":
        p_value = min(1.0, 2.0 * min(lower, upper))
    else:
        raise ValueError("alternative must be two-sided, greater, or less")
    return {
        "test": "sign test",
        "n": n,
        "positive": positive,
        "alternative": alternative,
        "p_value": p_value,
        "usable": True,
    }


def adjust_pvalues(pvalues: Sequence[float], method: str) -> Tuple[List[float], str]:
    """返回 (校正后 p 值, 实际使用的方法)。

    method: ``none`` / ``holm`` / ``bh``；未知值按 ``none`` 处理。
    输入中的 None 视为 1.0（不可检验的假设不参与排序优势）。
    """
    m = len(pvalues)
    values = [1.0 if p is None else float(p) for p in pvalues]
    method = (method or "none").strip().lower()
    if m <= 1 or method in ("none", ""):
        return values, "none"
    if method not in ("holm", "bh", "fdr_bh", "benjamini-hochberg"):
        return values, "none"

    order = sorted(range(m), key=lambda i: values[i])
    adjusted = [0.0] * m
    if method == "holm":
        running = 0.0
        for rank, index in enumerate(order):
            candidate = min(1.0, values[index] * (m - rank))
            running = max(running, candidate)
            adjusted[index] = running
        return adjusted, "holm"

    running = 1.0
    for rank in range(m - 1, -1, -1):
        index = order[rank]
        candidate = min(1.0, values[index] * m / (rank + 1))
        running = min(running, candidate)
        adjusted[index] = running
    return adjusted, "bh"


def leave_one_out(values: Sequence[float]) -> List[float]:
    if len(values) < 2:
        return []
    return [mean(list(values[:i]) + list(values[i + 1 :])) for i in range(len(values))]


def paired_differences(
    pairs: Iterable[Tuple[Optional[float], Optional[float]]]
) -> List[float]:
    diffs: List[float] = []
    for a, b in pairs:
        if a is None or b is None:
            continue
        diffs.append(float(a) - float(b))
    return diffs
