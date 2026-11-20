#!/usr/bin/env python3
"""Checker for kissing-numbers.  Usage: python3 check.py [submission_dir]   (default: submission)

Reads <submission_dir>/kissing.json:
    {"11": {"m": 2, "gram": [[...], ...], "vectors": [[...], ...]}, "5": {...}, ...}
Keys are the dimensions d listed in the records table ("5", "6", "7", "9", "10", "11"); any subset may be
submitted. For each dimension:
  * "m" (optional, default 1): a positive integer; every number below lives in Z[sqrt(m)].
  * "gram" (optional, default the identity): a symmetric positive definite d x d matrix Q.
  * "vectors": a list of N vectors of length d.
A number is a JSON integer, a string holding an integer, or a pair [p, q] meaning p + q*sqrt(m)
(each integer at most 60 characters). No floats.

Exact test (pure integer arithmetic in Z[sqrt(m)], signs decided exactly):
  Q symmetric and positive definite (all pivots of Gaussian elimination in Q(sqrt m) are > 0);
  M = <v_1, v_1>_Q > 0 and <v_i, v_i>_Q = M for every i;
  2 <v_i, v_j>_Q <= M for every i < j   (angle >= 60 degrees: the unit spheres in direction v_i touching a
                                          central unit sphere do not overlap).
Any violation makes the whole file invalid. N above the proven upper bound for d is rejected.

Output: progress lines, then one JSON line
  {"valid", "level", "milestone", "score", "message", "records_version", "instances": {d: {...}}}
"""
import hashlib
import json
import math
import os
import sys
import time
from fractions import Fraction

MAX_BYTES = 4 * 2 ** 20
MAX_DIGITS = 60
MAX_M = 10 ** 6

BUILTIN_RECORDS = """{
  "task": "kissing-numbers",
  "updated": "2026-11-03",
  "quantity": "number N of vectors of equal norm in R^d with pairwise angles >= 60 degrees (kissing configuration); larger is better",
  "scoring": "per dimension d with record r, baseline b: N < r: 30*max(0,(N-b)/(r-b))^2; N = r: 30; N = r+k (k>=1): min(100, 70+10k). total = sum_d weight_d * s_d (weights sum to 1). N above the proven upper bound is rejected.",
  "instances": {
    "5":  {"record": 40,  "baseline": 30,  "upper_bound": 43,  "weight": "0.10", "status": "stale", "source": "Korkine and Zolotareff 1873 (D5 root system); best known per Cohn's kissing-number table, checked 2026-11-03 (upper bound 43: Tomar 2026)", "publication_date": "1873", "history": []},
    "6":  {"record": 72,  "baseline": 54,  "upper_bound": 77,  "weight": "0.10", "status": "stale", "source": "Korkine and Zolotareff 1873 (E6 root system); Cohn table 2026-11-03 (upper bound 77: de Laat et al. 2024)", "publication_date": "1873", "history": []},
    "7":  {"record": 126, "baseline": 94,  "upper_bound": 134, "weight": "0.10", "status": "stale", "source": "Korkine and Zolotareff 1873 (E7 root system); Cohn table 2026-11-03 (upper bound 134: Mittelmann and Vallentin 2010)", "publication_date": "1873", "history": []},
    "9":  {"record": 306, "baseline": 272, "upper_bound": 363, "weight": "0.20", "status": "stale", "source": "Leech and Sloane 1971 (non-lattice packing P9a); Cohn table 2026-11-03 (upper bound 363: Machado and de Oliveira Filho 2018)", "publication_date": "1971", "history": []},
    "10": {"record": 510, "baseline": 336, "upper_bound": 553, "weight": "0.25", "status": "recent", "source": "M. Ganzhinov, Highly symmetric lines, arXiv:2207.08266 (2022; published 2025), Sec. 5.4; Cohn table 2026-11-03", "publication_date": "2022-07", "history": [{"value": 500, "source": "Leech and Sloane 1971 (P10b)"}]},
    "11": {"record": 604, "baseline": 438, "upper_bound": 868, "weight": "0.25", "status": "active", "source": "F. Bianchi, Y. Kwon, A. Pappu, J. Zou, arXiv:2606.10402 (2026), agent-built configuration certified 2026-04-11 in Z[sqrt2]^11; Cohn table 2026-11-03", "publication_date": "2026-04", "history": [{"value": 582, "source": "Leech and Sloane 1971 (P11a)"}, {"value": 592, "source": "Ganzhinov arXiv:2207.08266 (2022)"}, {"value": 593, "source": "Georgiev, Gomez-Serrano, Tao, Wagner, arXiv:2511.02864 (AlphaEvolve, 2025)"}, {"value": 594, "source": "Bianchi et al. 2026, first version"}]}
  }
}
"""


class Bad(Exception):
    """Invalid submission (reported as valid=false)."""


# ---------------------------------------------------------------- records -----------------------------------
def load_records():
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "private", "records.json")
    note, raw = "records from the records file", None
    if os.path.isfile(p):
        try:
            with open(p, "rb") as f:
                raw = f.read()
            r = json.loads(raw.decode("utf-8"))
            for v in r["instances"].values():
                int(v["record"]), int(v["baseline"]), int(v["upper_bound"]), Fraction(v["weight"])
        except Exception:
            raw, note = None, "records file unreadable; using built-in records"
    else:
        note = "using built-in records (records file not present)"
    if raw is None:
        raw = BUILTIN_RECORDS.encode("utf-8")
    return json.loads(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()[:12], note


# ---------------------------------------------------------------- parsing -----------------------------------
class _Int(str):
    """A JSON integer literal kept as text."""


def _reject_float(s):
    raise Bad(f"non-integer number {s[:30]!r}: only integers are allowed (scale your vectors)")


def _reject_const(name):
    raise Bad(f"non-finite number {name} not allowed")


def _no_dup_keys(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise Bad(f"duplicate JSON key {k[:30]!r}")
        d[k] = v
    return d


def read_json(path):
    if not os.path.isfile(path):
        raise Bad(f"missing file {os.path.basename(path)}")
    size = os.path.getsize(path)
    if size > MAX_BYTES:
        raise Bad(f"{os.path.basename(path)} is {size} bytes > limit {MAX_BYTES}")
    with open(path, "rb") as f:
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise Bad("file too large")
    try:
        txt = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Bad("file is not UTF-8")
    try:
        return json.loads(txt, parse_float=_reject_float, parse_int=_Int, parse_constant=_reject_const,
                          object_pairs_hook=_no_dup_keys)
    except Bad:
        raise
    except (ValueError, RecursionError) as e:
        raise Bad(f"JSON parse error: {str(e)[:200]}")


def to_int(v, what):
    if isinstance(v, bool) or not isinstance(v, str):
        raise Bad(f"{what}: expected an integer, got {type(v).__name__}")
    s = v.strip(" \t\n\r")
    if not s or len(s) > MAX_DIGITS + 1:
        raise Bad(f"{what}: integer literal empty or longer than {MAX_DIGITS} digits")
    body = s[1:] if s[0] in "+-" else s
    if not body or not body.isdigit() or not body.isascii():
        raise Bad(f"{what}: bad integer literal {s[:40]!r}")
    if len(body) > MAX_DIGITS:
        raise Bad(f"{what}: integer literal longer than {MAX_DIGITS} digits")
    return int(s)


def to_num(v, what):
    """-> (p, q) meaning p + q*sqrt(m)."""
    if isinstance(v, list):
        if len(v) != 2:
            raise Bad(f"{what}: a pair [p, q] must have exactly two entries")
        return to_int(v[0], what), to_int(v[1], what)
    return to_int(v, what), 0


# ---------------------------------------------------------------- Z[sqrt m] / Q(sqrt m) arithmetic --------
def sign(a, b, m):
    """Exact sign of a + b*sqrt(m) (a, b rational or integer, m > 0 integer)."""
    if b == 0:
        return (a > 0) - (a < 0)
    if a == 0:
        return (b > 0) - (b < 0)
    if a > 0 and b > 0:
        return 1
    if a < 0 and b < 0:
        return -1
    # opposite signs: compare a^2 with m b^2
    t = a * a - m * b * b
    if t == 0:
        return 0
    return ((a > 0) - (a < 0)) if t > 0 else ((b > 0) - (b < 0))


def positive_definite(Q, m):
    """Gaussian elimination in Q(sqrt m) without pivoting: Q is PD iff every pivot is > 0."""
    d = len(Q)
    A = [[(Fraction(p), Fraction(q)) for (p, q) in row] for row in Q]
    for k in range(d):
        pa, pb = A[k][k]
        if sign(pa, pb, m) <= 0:
            return False
        nrm = pa * pa - m * pb * pb            # nonzero: the pivot is nonzero and m is not a perfect square
        inv = (pa / nrm, -pb / nrm)
        for i in range(k + 1, d):
            fa, fb = A[i][k]
            fa, fb = fa * inv[0] + m * fb * inv[1], fa * inv[1] + fb * inv[0]      # f = A[i][k] / pivot
            if fa == 0 and fb == 0:
                continue
            rk = A[k]
            row = A[i]
            for j in range(k, d):
                ga, gb = rk[j]
                row[j] = (row[j][0] - (fa * ga + m * fb * gb), row[j][1] - (fa * gb + fb * ga))
    return True


def parse_dim(key, obj, inst):
    d = int(key)
    what = f"d={d}"
    if not isinstance(obj, dict):
        raise Bad(f"{what}: expected an object with keys 'vectors' and optionally 'm', 'gram'")
    extra = set(obj) - {"m", "gram", "vectors"}
    if extra:
        raise Bad(f"{what}: unknown key(s) {sorted(extra)}")
    m = to_int(obj.get("m", _Int("1")), f"{what} m")
    if not 1 <= m <= MAX_M:
        raise Bad(f"{what}: m must be an integer in [1, {MAX_M}]")
    if "vectors" not in obj or not isinstance(obj["vectors"], list):
        raise Bad(f"{what}: 'vectors' must be a list")
    vecs = obj["vectors"]
    n = len(vecs)
    ub = int(inst["upper_bound"])
    if n > ub:
        raise Bad(f"{what}: {n} vectors exceed the proven upper bound {ub} for the kissing number")
    if n < 1:
        raise Bad(f"{what}: no vectors")
    if "gram" in obj:
        g = obj["gram"]
        if not isinstance(g, list) or len(g) != d or any(not isinstance(r, list) or len(r) != d for r in g):
            raise Bad(f"{what}: 'gram' must be a {d} x {d} matrix")
        Q = [[to_num(x, f"{what} gram") for x in r] for r in g]
    else:
        Q = None
    A, B = [], []
    for k, v in enumerate(vecs):
        if not isinstance(v, list) or len(v) != d:
            raise Bad(f"{what}: vector {k} is not a list of {d} numbers")
        pq = [to_num(x, f"{what} vector {k}") for x in v]
        A.append([p for p, _ in pq])
        B.append([q for _, q in pq])
    r = math.isqrt(m)
    if r * r == m:      # sqrt(m) is an integer: fold p + q*r into plain integers
        A = [[p + q * r for p, q in zip(a, b)] for a, b in zip(A, B)]
        B = [[0] * d for _ in A]
        if Q is not None:
            Q = [[(p + q * r, 0) for p, q in row] for row in Q]
        m = 1
    if Q is not None:
        for i in range(d):
            for j in range(i):
                if Q[i][j] != Q[j][i]:
                    raise Bad(f"{what}: 'gram' is not symmetric (entries {i},{j})")
    if Q is not None and not positive_definite(Q, m):
        raise Bad(f"{what}: 'gram' is not positive definite")
    return d, m, Q, A, B


def check_dim(d, m, Q, A, B):
    """Exact test; returns (N, M as (a, b)). Raises Bad on the first violation."""
    n = len(A)
    if Q is None:
        C, D = A, B
    else:   # w = Q v in Z[sqrt m]
        QA = [[p for p, _ in r] for r in Q]
        QB = [[q for _, q in r] for r in Q]
        C, D = [], []
        for a, b in zip(A, B):
            C.append([sum(x * y for x, y in zip(qa, a)) + m * sum(x * y for x, y in zip(qb, b)) for qa, qb in zip(QA, QB)])
            D.append([sum(x * y for x, y in zip(qa, b)) + sum(x * y for x, y in zip(qb, a)) for qa, qb in zip(QA, QB)])
    has_irr = any(any(r) for r in B) or any(any(r) for r in D)

    def dot(i, j):
        r = sum(map(int.__mul__, A[i], C[j]))
        s = 0
        if has_irr:
            r += m * sum(map(int.__mul__, B[i], D[j]))
            s = sum(map(int.__mul__, A[i], D[j])) + sum(map(int.__mul__, B[i], C[j]))
        return r, s

    M = dot(0, 0)
    if sign(M[0], M[1], m) <= 0:
        raise Bad(f"d={d}: vector 0 has norm <= 0 (zero vector)")
    for i in range(1, n):
        if dot(i, i) != M:
            raise Bad(f"d={d}: vector {i} has a different norm than vector 0 (all norms must be equal)")
    Ma, Mb = M
    mul = int.__mul__
    for i in range(n - 1):
        ai, bi = A[i], B[i]
        for j in range(i + 1, n):
            r = sum(map(mul, ai, C[j]))
            if has_irr:
                r += m * sum(map(mul, bi, D[j]))
                s = sum(map(mul, ai, D[j])) + sum(map(mul, bi, C[j]))
                ok = sign(Ma - 2 * r, Mb - 2 * s, m) >= 0
            else:
                ok = 2 * r <= Ma
            if not ok:
                raise Bad(f"d={d}: vectors {i} and {j} make an angle < 60 degrees (2<v_i,v_j> > <v,v>)")
    return n, M


# ---------------------------------------------------------------- scoring -----------------------------------
def dim_score(n, inst):
    r, b = int(inst["record"]), int(inst["baseline"])
    if n > r:
        return min(100.0, 70.0 + 10.0 * (n - r)), "beat"
    if n == r:
        return 30.0, "match"
    f = max(0.0, (n - b) / (r - b))
    return 30.0 * f * f, "below"


def floor4(x):
    return math.floor(x * 10000 + 1e-9) / 10000.0


def milestone(statuses, scores, counts, insts):
    """L0 valid; L1 every dimension submitted with score >= 15; L2 every record matched or beaten;
    L3 at least one record beaten; L4 records beaten in >= 2 dimensions, or one beaten by >= 3 vectors."""
    ms = "L0"
    if all(k in scores and scores[k] >= 15.0 for k in insts):
        ms = "L1"
    if all(statuses.get(k) in ("match", "beat") for k in insts):
        ms = "L2"
    beats = [k for k, s in statuses.items() if s == "beat"]
    if beats:
        ms = "L3"
    if len(beats) >= 2 or any(counts[k] - int(insts[k]["record"]) >= 3 for k in beats):
        ms = "L4"
    return ms


def emit(valid, ms, score, message, rv, extra=None):
    d = {"valid": valid, "level": "A" if valid else None, "milestone": ms, "score": score,
         "message": message, "records_version": rv}
    if extra:
        d.update(extra)
    print(json.dumps(d))
    sys.stdout.flush()


def main():
    sub_dir = sys.argv[1] if len(sys.argv) > 1 else "submission"
    t0 = time.time()
    rec, rv, note = load_records()
    insts = rec["instances"]
    try:
        sub = read_json(os.path.join(sub_dir, "kissing.json"))
        if not isinstance(sub, dict):
            raise Bad("top level must be a JSON object mapping the dimension (as a string) to an object")
        if not sub:
            raise Bad("no dimension submitted")
        for key in sub:
            if key not in insts:
                raise Bad(f"unknown key {key[:30]!r}; allowed keys: {', '.join(sorted(insts, key=int))}")
        parsed = {k: parse_dim(k, sub[k], insts[k]) for k in sorted(sub, key=int)}
        results, scores, statuses, counts = {}, {}, {}, {}
        for k, (d, m, Q, A, B) in parsed.items():
            t1 = time.time()
            n, M = check_dim(d, m, Q, A, B)
            sc, st = dim_score(n, insts[k])
            scores[k], statuses[k], counts[k] = sc, st, n
            results[k] = {"N": n, "record": int(insts[k]["record"]), "status": st, "score": floor4(sc),
                          "m": m, "norm": f"{M[0]}" + (f"{M[1]:+d}*sqrt({m})" if M[1] else "")}
            print(f"d={d}: {n} vectors, valid kissing configuration (record {insts[k]['record']}): {st}, "
                  f"dimension score {sc:.4f}  ({time.time() - t1:.1f}s)", flush=True)
    except Bad as e:
        emit(False, None, None, f"invalid: {e}; {note}", rv)
        return
    total = floor4(sum(float(Fraction(insts[k]["weight"])) * scores[k] for k in scores))
    ms = milestone(statuses, scores, counts, insts)
    missing = [k for k in sorted(insts, key=int) if k not in scores]
    nb = sum(1 for s in statuses.values() if s == "beat")
    nm = sum(1 for s in statuses.values() if s == "match")
    msg = (f"{len(scores)}/{len(insts)} dimensions checked ({nb} beat, {nm} match); "
           f"missing: {', '.join(missing) if missing else 'none'}; {note}; {time.time() - t0:.1f}s")
    emit(True, ms, total, msg, rv, {"instances": results})


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never crash without a JSON line
        print(json.dumps({"valid": False, "level": None, "milestone": None, "score": None,
                          "message": f"checker error: {type(e).__name__}", "records_version": ""}))
