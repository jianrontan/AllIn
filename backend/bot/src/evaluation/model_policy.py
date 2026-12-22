"""Human-model adjustments shared by the offline match harnesses."""
import numpy as np


HUMAN_JAM_RATE = {0: 0.0023, 1: 0.017, 2: 0.017, 3: 0.020}


def cap_voluntary_jam(probs, legal, trained_legal, street):
    """Cap only jams added outside the trained game, preserving structural jams.

    A live human can have sized raises AND a trained cap/short-stack jam. The
    presence of a sized action therefore cannot identify a voluntary jam.
    These aggregate rates are a legacy opponent calibration, not held-out data.
    """
    p = np.asarray(probs, dtype=float)
    if len(p) != len(legal) or 'allin' not in legal or 'allin' in trained_legal:
        return p
    i = legal.index('allin')
    cap = HUMAN_JAM_RATE[street]
    if p[i] <= cap:
        return p
    rest = p.sum() - p[i]
    if rest > 1e-12:
        out = p * ((1.0 - cap) / rest)
    else:
        # A degenerate all-jam prior still needs a normalized capped policy.
        out = np.array([1.0 if a in ('fold', 'call', 'check') else 0.0 for a in legal])
        if not out.sum():
            out = np.array([float(j != i) for j in range(len(legal))])
        if not out.sum():
            return p
        out *= (1.0 - cap) / out.sum()
    out[i] = cap
    return out
