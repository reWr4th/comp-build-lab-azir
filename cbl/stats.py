"""Statistics: option effects, matchup interactions and empirical-Bayes shrinkage.

For one decision (e.g. "keystone" or "item bought in slot 2") we have records with:
  key  - the option chosen
  y    - the outcome (win, or win minus win probability at purchase time)
  E    - the 5 enemy champion keys (-1 if unknown)
  S    - optional: each enemy's state at that moment (0 behind, 1 even, 2 fed)

base(o)        = mean(y | o) - mean(y), shrunk toward 0
dev(o, e)      = mean(z | o, e) - mean(z | e), with z = y - mean(y | own option); shrunk toward 0
devs(o, e, s)  = dev(o, e) + shrunk( mean(z | o, e in s) - mean(z | e in s) - dev(o, e) )

Shrinkage: a raw estimate with sampling variance v is multiplied by tau2 / (tau2 + v),
where tau2 (the spread of the true effects) is estimated from all the estimates of that
kind (method of moments). Small samples are pulled strongly toward "no effect".
"""
from __future__ import annotations

import numpy as np

MIN_PICK = 0.005   # options below 0.5% pick rate are ignored
MIN_N = 30         # ... and options with fewer than 30 games
DEV_MIN_N = 8      # matchup cells with fewer games are not stored (treated as 0)
TAU2_MIN = 0.01 ** 2       # smallest spread allowed for real (non-zero) effects
TAU2_MAX = 0.08 ** 2
TAU2_DEFAULT = 0.015 ** 2


def _normal_logpdf(x, var):
    return -0.5 * (np.log(2 * np.pi * var) + x * x / var)


def eb_shrink(raw, var, valid):
    """Empirical-Bayes shrinkage with a spike-and-slab prior.

    Most matchup effects are ~0 (the spike) and a few are real (the slab, spread tau2).
    Fitted by EM on the `valid` cells; each estimate becomes
        P(real | data) * tau2 / (tau2 + var) * raw
    so clear, well-sampled effects survive and noisy cells are pulled to 0.
    Returns (shrunk estimates, tau2).
    """
    raw = np.asarray(raw, dtype=np.float64)
    var = np.asarray(var, dtype=np.float64)
    finite = np.isfinite(raw) & np.isfinite(var) & (var > 0)
    ok = valid & finite
    with np.errstate(divide="ignore", invalid="ignore"):
        if ok.sum() < 8:
            # Too few estimates to fit a mixture: plain normal prior.
            if ok.sum() >= 3:
                tau2 = float(np.mean(raw[ok] ** 2 - var[ok]))
                tau2 = min(max(tau2, TAU2_DEFAULT), TAU2_MAX)
            else:
                tau2 = TAU2_DEFAULT
            factor = np.where(finite, tau2 / (tau2 + var), 0.0)
            return np.where(finite, raw * factor, 0.0), tau2

        x = raw[ok]
        v = var[ok]
        # Maximise the marginal likelihood over a grid of (tau2, pi):
        #   sum log( pi * N(x; 0, tau2 + v) + (1 - pi) * N(x; 0, v) )
        # A grid handles the very different sample sizes of the cells properly.
        taus = np.exp(np.linspace(np.log(np.sqrt(TAU2_MIN)), np.log(np.sqrt(TAU2_MAX)), 36))
        pis = np.exp(np.linspace(np.log(0.002), np.log(0.95), 48))
        l0 = _normal_logpdf(x, v)
        best = (-np.inf, TAU2_DEFAULT, 0.2)
        for t in taus:
            l1 = _normal_logpdf(x, t * t + v)
            a = np.log(pis)[:, None] + l1[None, :]
            b = np.log1p(-pis)[:, None] + l0[None, :]
            m = np.maximum(a, b)
            ll = (m + np.log(np.exp(a - m) + np.exp(b - m))).sum(axis=1)
            k = int(np.argmax(ll))
            if ll[k] > best[0]:
                best = (float(ll[k]), float(t * t), float(pis[k]))
        _, tau2, pi = best

        v_all = np.where(finite, var, 1.0)
        x_all = np.where(finite, raw, 0.0)
        l1 = np.log(pi) + _normal_logpdf(x_all, tau2 + v_all)
        l0 = np.log(1 - pi) + _normal_logpdf(x_all, v_all)
        post = 1.0 / (1.0 + np.exp(np.clip(l0 - l1, -50, 50)))
        out = np.where(finite, post * tau2 / (tau2 + v_all) * x_all, 0.0)
    return out, tau2


def _index(keys):
    uniq = {}
    inv = np.empty(len(keys), dtype=np.int64)
    for i, k in enumerate(keys):
        inv[i] = uniq.setdefault(k, len(uniq))
    return list(uniq), inv


def _r(x, nd=5):
    return float(round(float(x), nd))


def type_effects(inv, cnt, cand, yd, T, ridge: float = 1.0):
    """Per option, the slope of the outcome on each enemy-type count (how much it changes per
    extra enemy of that type), minus the average option's slope; shrunk like everything else.
    Returns (K x F effects, ok mask)."""
    K = len(cnt)
    F = T.shape[1]
    betas = np.full((K, F), np.nan)
    bvar = np.full((K, F), np.nan)
    for k in range(K):
        if not cand[k]:
            continue
        m = inv == k
        n = int(m.sum())
        if n < F + 10:
            continue
        X = np.column_stack([np.ones(n), T[m]])
        reg = np.eye(F + 1) * ridge
        reg[0, 0] = 1e-9
        try:
            inv_xtx = np.linalg.inv(X.T @ X + reg)
        except np.linalg.LinAlgError:
            continue
        b = inv_xtx @ (X.T @ yd[m])
        resid = yd[m] - X @ b
        s2 = float(resid @ resid) / max(n - F - 1, 1)
        betas[k] = b[1:]
        bvar[k] = s2 * np.diag(inv_xtx)[1:]
    # Features with almost no variation (e.g. never fed yet) can't be estimated.
    spread = T.std(axis=0)
    ok = np.isfinite(betas) & (spread > 0.05)[None, :]
    w = np.where(ok, cnt[:, None], 0.0)
    bbar = (np.where(ok, betas, 0.0) * w).sum(0) / np.maximum(w.sum(0), 1)
    raw = np.where(ok, betas - bbar[None, :], np.nan)
    eff, _ = eb_shrink(raw, np.where(ok, bvar, np.nan), ok)
    eff[~ok] = 0.0
    return eff, ok


def decision(keys, y, E=None, S=None, min_pick=MIN_PICK, min_n=MIN_N,
             interactions=True, y_dev=None, T=None, T_names=None) -> dict:
    """Stats for one decision. Returns {"n", "mean", "options": [...]}, options sorted by pick.

    y      outcome for the option's general value (base), e.g. the full-game WPA.
    y_dev  outcome for the matchup effects (dev/devs), e.g. the win probability change in the
           minutes after the purchase: less noisy and credited to this item alone. Same as y if
           not given.
    T      optional (n x F) counts of enemy types per record (e.g. number of enemy assassins,
           number of fed enemy assassins); T_names their names. Type effects ("tdev") are
           learned first, pooled over all champions of a type; the champion effects (dev/devs)
           are then learned from what types don't explain.
    """
    y = np.asarray(y, dtype=np.float64)
    n = len(keys)
    if n == 0:
        return {"n": 0, "mean": 0.0, "options": []}
    uniq, inv = _index(keys)
    K = len(uniq)
    cnt = np.bincount(inv, minlength=K).astype(np.float64)
    sums = np.bincount(inv, weights=y, minlength=K)
    ybar = float(y.mean())
    vy = max(float(y.var()), 1e-4)
    mean_o = sums / cnt
    raw = mean_o - ybar
    cand = (cnt / n >= min_pick) & (cnt >= min_n)
    thin = False
    if not cand.any():
        # Thin data: still offer the most common options (they get low confidence).
        top = np.argsort(-cnt)[:3]
        cand[top[cnt[top] >= 5]] = True
        thin = bool(cand.any())
    base, tau2_base = eb_shrink(raw, vy / cnt, cand)

    dev = devs = No = Nos = None
    tdev = None
    champs: list[int] = []
    if interactions and E is not None and cand.any():
        yd = y if y_dev is None else np.asarray(y_dev, dtype=np.float64)
        if T is not None and T_names:
            T = np.asarray(T, dtype=np.float64)
            tdev, _ = type_effects(inv, cnt, cand, yd, T)
            yd = yd - (T * tdev[inv]).sum(axis=1)   # what types don't explain
        sums_d = np.bincount(inv, weights=yd, minlength=K)
        vy_d = max(float(yd.var()), 1e-5)
        E = np.asarray(E, dtype=np.int64)
        champs = sorted(set(int(c) for c in np.unique(E) if c >= 0))
        C = len(champs)
        lut = np.full(max(champs, default=0) + 2, -1, dtype=np.int64)
        for i, c in enumerate(champs):
            lut[c] = i
        Ei = np.where(E >= 0, lut[np.clip(E, 0, len(lut) - 1)], -1)
        slots = E.shape[1]
        rep_o = np.repeat(inv, slots)
        rep_y = np.repeat(yd, slots)
        ef = Ei.ravel()
        m = ef >= 0
        Sy = np.zeros((K, C))
        No = np.zeros((K, C))
        np.add.at(Sy, (rep_o[m], ef[m]), rep_y[m])
        np.add.at(No, (rep_o[m], ef[m]), 1.0)
        no = cnt[:, None]
        p_oe = No / no                          # share of option-o games with enemy e
        with np.errstate(divide="ignore", invalid="ignore"):
            # Difference in differences: how much more option o's outcome rises when e is
            # an enemy, compared with the average option.
            d_oe = Sy / No - (sums_d[:, None] - Sy) / (no - No)
            ok = np.isfinite(d_oe) & (No > 0) & (no - No > 0)
            w = np.where(ok, No, 0.0)
            d_bar = (np.where(ok, d_oe, 0.0) * w).sum(0) / np.maximum(w.sum(0), 1)
            # Scale by (1 - p): the change from base(o) when e is present.
            raw_oe = np.where(ok, (d_oe - d_bar[None, :]) * (1 - p_oe), np.nan)
            var_oe = vy_d * (1 / No + 1 / (no - No)) * (1 - p_oe) ** 2
        dev, _ = eb_shrink(raw_oe, var_oe, ok & (No >= 20) & cand[:, None])
        dev[~ok] = 0.0

        if S is not None:
            sf = np.asarray(S, dtype=np.int64).ravel()
            Sys = np.zeros((K, C, 3))
            Nos = np.zeros((K, C, 3))
            np.add.at(Sys, (rep_o[m], ef[m], sf[m]), rep_y[m])
            np.add.at(Nos, (rep_o[m], ef[m], sf[m]), 1.0)
            with np.errstate(divide="ignore", invalid="ignore"):
                without = ((sums_d[:, None] - Sy) / (no - No))[:, :, None]
                d_s = Sys / Nos - without
                ok_s = np.isfinite(d_s) & (Nos > 0) & ok[:, :, None]
                ws = np.where(ok_s, Nos, 0.0)
                d_bar_s = (np.where(ok_s, d_s, 0.0) * ws).sum(0) / np.maximum(ws.sum(0), 1)
                raw_s = (d_s - d_bar_s[None, :, :]) * (1 - p_oe)[:, :, None]
                diff = np.where(ok_s, raw_s - np.nan_to_num(raw_oe)[:, :, None], np.nan)
                var_s = vy_d * (1 / Nos + 1 / np.maximum(No, 1)[:, :, None]) * ((1 - p_oe) ** 2)[:, :, None]
            delta, _ = eb_shrink(diff, var_s, ok_s & (Nos >= 20) & cand[:, None, None])
            delta[~ok_s] = 0.0
            devs = dev[:, :, None] + delta

    options = []
    order = np.argsort(-cnt)
    for k in order:
        if not cand[k]:
            continue
        opt = {"id": uniq[k], "n": int(cnt[k]), "pick": _r(cnt[k] / n, 4),
               "base": _r(base[k]), "raw": _r(raw[k])}
        if tdev is not None:
            opt["tdev"] = {name: _r(tdev[k, f]) for f, name in enumerate(T_names) if abs(tdev[k, f]) >= 1e-4}
        if dev is not None:
            opt["dev"] = {str(champs[c]): _r(dev[k, c]) for c in range(len(champs))
                          if No[k, c] >= DEV_MIN_N and abs(dev[k, c]) >= 1e-4}
            if devs is not None:
                opt["devs"] = {str(champs[c]): [_r(v) for v in devs[k, c]] for c in range(len(champs))
                               if No[k, c] >= DEV_MIN_N}
        options.append(opt)
    return {"n": int(n), "mean": _r(ybar), "tau_base": _r(np.sqrt(tau2_base)), "thin": thin,
            "options": options}


def path_effects(first, item, y, group_base: dict, min_n: int = 10) -> dict:
    """Item effect within a slot given the first item: {first: {item: value}}."""
    first = np.asarray(first)
    item = np.asarray(item)
    y = np.asarray(y, dtype=np.float64)
    if len(y) == 0:
        return {}
    vy = max(float(y.var()), 1e-4)
    ybar = y.mean()
    raw_i = {}
    for it in np.unique(item):
        raw_i[int(it)] = y[item == it].mean() - ybar
    cells = []
    for f in np.unique(first):
        mf = first == f
        if mf.sum() < min_n * 2:
            continue
        ybar_f = y[mf].mean()
        for it in np.unique(item[mf]):
            mi = mf & (item == it)
            n = int(mi.sum())
            if n < min_n or int(it) not in group_base:
                continue
            r_if = y[mi].mean() - ybar_f
            cells.append((int(f), int(it), r_if - raw_i[int(it)], vy / n))
    if not cells:
        return {}
    deltas, _ = eb_shrink([c[2] for c in cells], [c[3] for c in cells], np.ones(len(cells), bool))
    out: dict[str, dict[str, float]] = {}
    for (f, it, _, _), d in zip(cells, deltas):
        out.setdefault(str(f), {})[str(it)] = _r(group_base[it] + d)
    return out


def exclusive_pairs(builds: list[list[int]], items: list[int], min_expected: float = 5.0) -> list[list[int]]:
    """Pairs of common items that never appear in the same build (unique passives etc.)."""
    if not builds:
        return []
    pos = {it: i for i, it in enumerate(items)}
    M = np.zeros((len(builds), len(items)), dtype=np.float64)
    for g, build in enumerate(builds):
        for it in build:
            if it in pos:
                M[g, pos[it]] = 1
    n = M.sum(0)
    co = M.T @ M
    N = len(builds)
    out = []
    for a in range(len(items)):
        for b in range(a + 1, len(items)):
            expected = n[a] * n[b] / N
            if co[a, b] == 0 and expected >= min_expected:
                out.append([items[a], items[b]])
    return out
