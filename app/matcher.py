"""Matching engine.

Works on plain "items". An item is one line from either side:
    key        unique id (str)
    side       "bank" | "book"
    dir        "out" (money left the bank) | "in" (money came in)
    date       datetime.date
    amount     positive float
    name       counter-party name (payee / payer / borrower)
    ref        bank UTR / reference (bank side)
    cheque     cheque number (bank side)
    l4         last-4 of UPI ref typed in ERP (book side)
    instr_no   instrument number typed in ERP (book side)
    loan_ac    loan account number (book side)
    text       all searchable text on the line
    carried    True if this item is an open item from an earlier day

Rules: amounts must be equal to the paisa, direction must agree (bank debit
<-> book payment, bank credit <-> book receipt), and dates must be within the
window. Everything the engine is unsure about is marked "review", never
silently accepted.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import timedelta

from rapidfuzz import fuzz

TOL = 0.005
STRONG = 85
PARTIAL = 60      # payments: flag for review from 60%
PARTIAL_IN = 72   # collections: be stricter, payers are often relatives
GROUP_NAME = 85   # every member of a "same name" group must clearly be the same person
AGENCY_CHARGE = re.compile(r"\bTECH\s*-?\s*PROCESS", re.I)
AGENCY_CHARGE_MAX = 5000.0   # a TECHPROCESS debit above this is not a routine charge: it stays an exception of its own
TITLES = re.compile(r"\b(MRS|MR|MS|SMT|SRI|SHRI|DR|MISS|KUM)\b\.?")


BANK_LABEL = re.compile(r"^\s*(?:KYC\s+COMPLIED\s+ACCOUNT|INTEREST\s+FOR\s+NCD\s+SUBORDINATE|"
                        r"NCD\s+SUB\s+DEBT\s+INTEREST|(?:TO\s+A/)?C\s*:)\s*(?=\S)", re.I)
LABOUR_WORDS = re.compile(r"\bLABOU?R\b", re.I)
NOT_A_NAME = {"WELFARE", "SALARY", "RENT", "ESI", "EPFO", "GST", "TDS", "BRANCH", "PAID", "BANK", "TECHPROCESS", "CASH",
              "DEPOSIT", "TRANSFER", "HEAD", "OFFICE", "FREEMEN", "INVESTMENTS", "PRIVATE", "LIMITED"}
RETURNED = re.compile(r"\bRAP-REV\b|\b(?:IMPS|NEFT|RTGS|UPI)/REV\b", re.I)


def payee(name: str) -> str:
    """The person in a bank narration, without the label SIB prints before it ("KYC Complied Account <NAME>")."""
    return re.sub(r"\s*\(\d+\)\s*$", "", BANK_LABEL.sub("", name or "")).strip()


def is_agency_charge(b: dict) -> bool:
    return (b["side"] == "bank" and b["dir"] == "out" and b["amount"] <= AGENCY_CHARGE_MAX
            and bool(AGENCY_CHARGE.search(b.get("text") or b.get("name") or "")))


def clean_name(s: str) -> str:
    s = str(s or "").upper()
    s = TITLES.sub(" ", s)
    s = re.sub(r"[^A-Z ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def name_score(a: str, b: str) -> float:
    a, b = clean_name(a), clean_name(b)
    if not a or not b:
        return 0.0
    s = max(fuzz.token_set_ratio(a, b), fuzz.WRatio(a, b))
    # bank narrations cut names at ~20 chars: "SHALEEPH KUMAR E K" vs "SHALEEPH KUMAR E K..."
    ca, cb = a.replace(" ", ""), b.replace(" ", "")
    short, long_ = sorted((ca, cb), key=len)
    if len(short) >= 5 and long_.startswith(short):
        s = max(s, 92)
    return float(s)


def _sig(s: str) -> list[str]:
    return [t for t in clean_name(s).split() if len(t) >= 3]


def given_names_agree(a: str, b: str) -> bool:
    """The leading name of one side must appear in the other (initials ignored).
    Stops 'SUNIL KUMAR' vs 'ANIL KUMAR' or 'MARY JACOB' vs 'MARY KRISHNAKUMAR' passing as strong."""
    ta, tb = _sig(a), _sig(b)
    if not ta or not tb:
        return False

    def close(x, y):
        return x == y or (min(len(x), len(y)) >= 4 and (x.startswith(y) or y.startswith(x))) or fuzz.ratio(x, y) >= 88

    if not (any(close(ta[0], y) for y in tb) or any(close(tb[0], x) for x in ta)):
        return False
    # both have a surname / second name: every word on the shorter side must appear on the other
    if len(ta) >= 2 and len(tb) >= 2:
        short, long_ = sorted((ta, tb), key=len)
        return all(any(close(x, y) for y in long_) for x in short)
    return True


def strong_name(a: str, b: str) -> float | None:
    s = name_score(a, b)
    return s if s >= STRONG and given_names_agree(a, b) else None


_GENERIC = {"BRANCH", "NORTH", "SOUTH", "EAST", "WEST", "ROAD", "JUNCTION", "KAVALA", "TRANSFER", "FROM",
            "ACCOUNT", "COLLECTION", "SWEEP", "RECEIVED", "BANK", "SOUTH", "INDIAN", "INTER"}


def _abbrev_score(w: str, h: str) -> float:
    """`h` is a shortened form of `w` (or the reverse): KANICHU ~ KANICHUKULANGARA. At least 5 letters,
    and the overlapping part must agree (one typo tolerated in longer stems)."""
    short, long_ = (h, w) if len(h) <= len(w) else (w, h)
    if len(short) < 5 or len(short) == len(long_):
        return 0.0
    head = long_[:len(short)]
    if head == short or (len(short) >= 7 and fuzz.ratio(head, short) >= 85):
        return 88.0
    return 0.0


def branch_score(branch: str, hay: str, known: tuple = ()) -> float:
    """Best match of any distinctive place-name word of `branch` against the words of `hay`.

    Tolerates spelling variants (KALADY~KALADI, AZHIKODE~AZHICODE), a name split or joined
    (KANICHU KULANGARA ~ KANICHUKULANGARA) and a shortened name (KANICHU ~ KANICHUKULANGARA).
    A shortened name only counts when it fits no other branch in `known`."""
    words = [w for w in branch.split() if len(w) >= 4 and w not in _GENERIC]
    raw = hay.split()
    hw = [w for w in raw if len(w) >= 4]
    hw += [a + b for a, b in zip(raw, raw[1:]) if len(a) >= 3 and len(b) >= 3]   # split names
    if len(words) >= 2:
        words.append("".join(words))                                               # joined names
    if not words or not hw:
        return 0.0
    others = [o for o in known if o and o not in words]
    best = 0.0
    for w in words:
        for h in hw:
            sc = fuzz.ratio(w, h)
            if sc < 80:
                ab = _abbrev_score(w, h)
                if ab and len(h) < len(w) and any(_abbrev_score(o, h) or o == h for o in others):
                    ab = 0.0      # "KANI" could be more than one branch: not evidence
                sc = max(sc, ab)
            best = max(best, sc)
    return float(best)


def same_amount(a: float, b: float) -> bool:
    return abs(a - b) <= TOL


def days_apart(a, b) -> int:
    return abs((a - b).days)


def find_subset(target: float, items: list[dict], max_size: int = 6, max_items: int = 24) -> list[dict] | None:
    """Smallest subset of items (size >= 2) whose amounts sum to target. Bounded search."""
    pool = sorted(items[:max_items], key=lambda x: -x["amount"])
    tgt = round(target * 100)
    amts = [round(i["amount"] * 100) for i in pool]
    n = len(pool)
    suffix = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix[i] = suffix[i + 1] + amts[i]
    best: list[int] | None = None
    budget = [50000]  # hard cap on search steps

    def dfs(start, remaining, chosen):
        nonlocal best
        budget[0] -= 1
        if budget[0] <= 0:
            return
        if remaining == 0 and len(chosen) >= 2:
            if best is None or len(chosen) < len(best):
                best = list(chosen)
            return
        if len(chosen) >= max_size or (best is not None and len(chosen) + 1 >= len(best)):
            return
        for i in range(start, n):
            if i > start and amts[i] == amts[i - 1]:
                continue  # identical amounts give identical sums — try each value once per level
            if amts[i] > remaining:
                continue
            if suffix[i] < remaining:
                return
            chosen.append(i)
            dfs(i + 1, remaining - amts[i], chosen)
            chosen.pop()

    if n >= 2 and sum(amts) >= tgt:
        dfs(0, tgt, [])
    return [pool[i] for i in best] if best else None


class Matcher:
    def __init__(self, bank: list[dict], book: list[dict], window_days: int = 7,
                 pool_collections: bool = True, holidays=frozenset(), branches=()):
        self.holidays = holidays
        self.branches = tuple(branches)
        self.bank = bank
        self.book = book
        for b in bank:
            if BANK_LABEL.match(b.get("name") or ""):
                b["name"] = payee(b["name"])
        self.window = window_days
        self.pool_collections = pool_collections
        self.used: set[str] = set()
        self.matches: list[dict] = []
        self.extras: dict[str, str] = {}     # open line -> why it is only "one of" several alike

    # ------------------------------------------------------------------ plumbing
    def placeholder_refs(self) -> set[str]:
        if getattr(self, "_placeholders", None) is None:
            names = defaultdict(set)
            for k in self.book:
                if k["dir"] == "in" and k.get("l4"):
                    names[(k["l4"], k["date"])].add(clean_name(k["name"]))
            bank_l4 = {(b.get("ref") or "")[-4:] for b in self.bank if b["dir"] == "in"}
            self._placeholders = {l4 for (l4, _), ns in names.items() if len(ns) >= 3 and l4 not in bank_l4}
        return self._placeholders

    def free(self, items, direction):
        return [i for i in items if i["dir"] == direction and i["key"] not in self.used]

    def add(self, bank_items, book_items, method, confidence, note=""):
        for i in (*bank_items, *book_items):
            self.used.add(i["key"])
        self.matches.append({
            "bank": [i["key"] for i in bank_items],
            "book": [i["key"] for i in book_items],
            "method": method,
            "confidence": confidence,
            "note": note,
        })

    def ok_dates(self, bi, ki):
        return days_apart(bi["date"], ki["date"]) <= self.window

    def pair_pass(self, direction, accept, method, confidence, note_fn=None):
        """Greedy one-to-one pass: best-scoring pairs first. A 'strong' pair is downgraded to
        'review' when another free candidate with the same amount scores almost as well."""
        banks = self.free(self.bank, direction)
        books = self.free(self.book, direction)
        by_amt = defaultdict(list)
        for k in books:
            by_amt[round(k["amount"], 2)].append(k)
        pairs = []
        for b in banks:
            for k in by_amt.get(round(b["amount"], 2), []):
                if not self.ok_dates(b, k):
                    continue
                sc = accept(b, k)
                if sc is not None:
                    pairs.append((sc, -days_apart(b["date"], k["date"]), b, k))
        pairs.sort(key=lambda p: (p[0], p[1]), reverse=True)
        for sc, _, b, k in pairs:
            if b["key"] in self.used or k["key"] in self.used:
                continue
            conf, note = confidence, (note_fn(b, k, sc) if note_fn else "")
            if confidence == "strong":
                rivals = [p for p in pairs if p[0] >= sc - 3 and (p[2] is b) != (p[3] is k)
                          and (p[2] is b or p[3] is k)
                          and p[2]["key"] not in self.used and p[3]["key"] not in self.used]
                if rivals:
                    other = rivals[0][3] if rivals[0][2] is b else rivals[0][2]
                    conf = "review"
                    note = (f"Ambiguous: '{other['name']}' ({other['side']}, {other['date']:%d-%m-%Y}) has the same "
                            f"amount and a similar name — confirm the right pair")
            self.add([b], [k], method if conf == confidence else method + " (ambiguous)", conf, note)

    # ------------------------------------------------------------------ passes
    def run(self, directions=("out", "in")) -> list[dict]:
        for direction in directions:
            self.reference_pass(direction)
            if direction == "out":
                self.agency_charge_pass()
            if direction == "in":
                self.nach_pass()
            self.sweep_pass(direction)
            if direction == "in":
                self.utr_l4_passes()
            self.pair_pass(direction, lambda b, k: strong_name(b["name"], k["name"]), "Amount + name", "strong")
            if direction == "out":
                self.renewal_pass()
            self.group_passes(direction)
            if direction == "in":
                self.jlg_group_pass()
            floor = PARTIAL if direction == "out" else PARTIAL_IN
            self.pair_pass(direction,
                           lambda b, k, floor=floor: s if (s := name_score(b["name"], k["name"])) >= floor else None,
                           "Amount + partial name", "review",
                           lambda b, k, s: f"Name similarity {s:.0f}% — bank '{b['name']}' vs book '{k['name']}'")
            self.narration_pass(direction, same_day=True)
            if direction == "out":
                self.returned_pass()
                self.narration_net_pass()
                self.person_total_pass()
                self.same_count_pass("out")
                self.payment_day_total_pass()
                # Payments: a unique amount on the day is strong evidence, but the name must be checked.
                self.unique_amount_pass(direction)
            else:
                self.transfer_group_pass()
                # Large credits are fund transfers (own accounts, loans taken), not EMIs: one of a kind on the day.
                self.unique_amount_pass(direction, min_amount=BIG_CREDIT, same_day_only=True)
                self.contra_pass()
                self.renewal_nil_pass()
                self.gold_sale_pass()
                if self.pool_collections:
                    self.pooled_pass()
                    self.same_count_pass("in")
        return self.matches

    # -- vouchers without a name of their own: salary, rent, statutory dues, labour renewal …
    def _named(self, b, k) -> int:
        """How well the bank's payee is written in a voucher that has no customer name: 0 no, 1 first name, 2 full."""
        toks = [t for t in clean_name(payee(b.get("name"))).split() if len(t) >= 3 and t not in NOT_A_NAME]
        if not toks or k.get("name") and k.get("loan_ac"):
            return 0
        words = clean_name((k.get("narration") or k.get("text") or "").split(", A/c:")[0]).split()
        joined = "".join(words)
        near = lambda t: any(w[:1] == t[:1] and fuzz.ratio(w, t) >= 80 for w in words if len(w) >= 3)
        hits = [near(t) for t in toks]
        if all(hits) or "".join(toks) in joined:
            return 2
        return 1 if hits[0] or (len(toks[0]) >= 5 and toks[0] in joined) else 0

    def person_total_pass(self):
        """One transfer to an investor for the interest of many certificates (NCD, sub debt), each its own voucher,
        booked at most three days before."""
        squash = lambda n: clean_name(n).replace(" ", "")
        for b in sorted(self.free(self.bank, "out"), key=lambda x: -x["amount"]):
            if not b.get("name"):
                continue
            ks = [k for k in self.free(self.book, "out") if k.get("name") and 0 <= (b["date"] - k["date"]).days <= 3
                  and k["amount"] < b["amount"] - TOL
                  and (squash(k["name"]) == squash(b["name"]) or strong_name(b["name"], k["name"]))][:60]
            target, reach = round(b["amount"] * 100), {0: []}
            for k in ks:
                for t, members in list(reach.items()):
                    n = t + round(k["amount"] * 100)
                    if n <= target and n not in reach and len(reach) < 20000:
                        reach[n] = members + [k]
                if target in reach:
                    break
            if len(reach.get(target, [])) >= 2:
                got = reach[target]
                self.add([b], got, "One transfer = several vouchers of the same person", "strong",
                         f"{b['name']}: {len(got)} vouchers add up to {b['amount']:,.2f}")

    def narration_pass(self, direction, same_day=False):
        """Same amount, same day (or within the window) and the payee is written in the voucher's narration."""
        pairs = []
        books = [k for k in self.free(self.book, direction) if not k.get("loan_ac")]
        for b in self.free(self.bank, direction):
            for k in books:
                if same_amount(b["amount"], k["amount"]) and self.ok_dates(b, k) \
                        and (not same_day or b["date"] == k["date"]) and (s := self._named(b, k)):
                    pairs.append((-s, days_apart(b["date"], k["date"]), str(b["key"]), str(k["key"]), b, k))
        for s, gap, _, _, b, k in sorted(pairs, key=lambda p: p[:4]):
            if b["key"] in self.used or k["key"] in self.used:
                continue
            self.add([b], [k], "Amount + name in narration", "strong" if s == -2 or gap == 0 else "review",
                     f"Bank payee '{b['name']}' is written in the narration of Vchr {k.get('vno')}")

    def returned_pass(self):
        """The bank returned a payment (RAP-REV, IMPS/REV) and it was paid again: the credit and the second debit
        cancel, and the voucher stays with the first debit."""
        for c in self.free(self.bank, "in"):
            if not RETURNED.search(c.get("text") or ""):
                continue
            named = [d for d in self.free(self.bank, "out") if same_amount(d["amount"], c["amount"])
                     and self.ok_dates(c, d)]
            who = [d for d in named if c.get("name") and re.search(r"[A-Za-z]{3}", c["name"])
                   and name_score(re.sub(r"\s+(FI|N FI)$", "", c["name"]), d["name"]) >= STRONG]
            pick = who or (named if len(named) == 1 else [])
            if pick:
                d = min(pick, key=lambda d: days_apart(d["date"], c["date"]))
                self.add([c, d], [], "Returned by the bank and paid again", "strong" if who else "review",
                         f"Return of {c['date']:%d-%m-%Y} cancels the payment to {d['name']} of {d['date']:%d-%m-%Y}")

    def narration_net_pass(self):
        """One voucher paid to several people, several vouchers paid in one debit, or a salary paid after deducting the
        person's own loan instalments booked as receipts the same day."""
        for k in self.free(self.book, "out"):
            if k.get("loan_ac"):
                continue
            day = [b for b in self.free(self.bank, "out") if b["date"] == k["date"] and self._named(b, k)]
            smaller = [b for b in day if b["amount"] < k["amount"] - TOL]
            sub = find_subset(k["amount"], smaller, max_size=4) if len(smaller) >= 2 else None
            if sub:
                self.add(sub, [k], "One voucher paid in several debits", "strong",
                         f"Vchr {k.get('vno')} = " + " + ".join(f"{b['name']} {b['amount']:,.2f}" for b in sub))
                continue
            for b in smaller:
                own = [r for r in self.free(self.book, "in") if r["date"] == k["date"] and r.get("name")
                       and strong_name(b["name"], r["name"])]
                target = round(k["amount"] - b["amount"], 2)
                one = [r for r in own if same_amount(r["amount"], target)]
                got = one[:1] or find_subset(target, own, max_size=4)
                if got:
                    self.add([b], [k, *got], "Paid net of loan instalments", "strong",
                             f"{b['name']}: Vchr {k.get('vno')} {k['amount']:,.2f} − own instalments "
                             + " + ".join(f"{r['amount']:,.2f} (Vchr {r.get('vno')})" for r in got)
                             + f" = {b['amount']:,.2f}")
                    break
        for b in self.free(self.bank, "out"):
            ks = [k for k in self.free(self.book, "out") if k["date"] == b["date"] and not k.get("loan_ac")
                  and k["amount"] < b["amount"] - TOL and self._named(b, k)]
            sub = find_subset(b["amount"], ks) if len(ks) >= 2 else None
            if sub:
                self.add([b], sub, "Several vouchers paid in one debit", "strong",
                         f"{b['name']}: {len(sub)} vouchers add up to this debit")

    def same_count_pass(self, direction):
        """On one day the same amount appears equally often on both sides, but nothing ties line to line (a relative
        paid, or the voucher only says NET SALARY). The money agrees, so they are settled together."""
        banks, books = defaultdict(list), defaultdict(list)
        for i in self.free(self.bank, direction):
            if not i.get("carried") and not RETURNED.search(i.get("text") or ""):
                banks[(i["date"], round(i["amount"], 2))].append(i)
        for i in self.free(self.book, direction):
            if not i.get("carried"):
                books[(i["date"], round(i["amount"], 2))].append(i)
        per_day = defaultdict(list)
        for key, bl in banks.items():
            kl = books.get(key, [])
            if direction == "in":
                if kl:
                    per_day[key[0]].append((key[1], bl, kl))
                continue
            if len(bl) != len(kl) or any(k.get("loan_ac") or k.get("name") for k in kl):
                continue
            if len(bl) >= 2:
                self.add(bl, kl, "Same amount and count on the day", "review",
                         f"{len(bl)} × {key[1]:,.2f} on {key[0]:%d-%m-%Y}: bank "
                         + ", ".join(b["name"] or "—" for b in bl[:6]) + " / book "
                         + ", ".join(k["name"] or f"Vchr {k.get('vno')}" for k in kl[:6]))
        # collections: one group for the day, never a lone pair (a single receipt that only shares its amount with
        # an unrelated credit must stay visible)
        # Counts may differ (11 credits of 800, 10 receipts of 800): the closest names are settled, the surplus stays
        # open and says that it is only one of several alike (decided 28-12-2026).
        for d, groups in per_day.items():
            if sum(min(len(b), len(k)) for _, b, k in groups) < 2:
                continue
            bl, kl, parts = [], [], []
            for amt, bs, ks in groups:
                n = min(len(bs), len(ks))
                ranked = sorted(((name_score(b["name"], k["name"]), str(b["key"]), str(k["key"]), b, k)
                                 for b in bs for k in ks), key=lambda p: (-p[0], p[1], p[2]))
                gb, gk = {}, {}
                for _, x, y, b, k in ranked:
                    if x not in gb and y not in gk:
                        gb[x], gk[y] = b, k
                bl += gb.values()
                kl += gk.values()
                parts.append(f"{n} × {amt:,.0f}")
                for side, alls, got in (("bank credits", bs, gb), ("book receipts", ks, gk)):
                    rest = [i for i in alls if str(i["key"]) not in got]
                    for i in rest:
                        self.extras[i["key"]] = (
                            f"One of {len(alls)} {side} of {amt:,.0f} on {d:%d-%m-%Y}, against {n} on the other side: {len(rest)} "
                            "is left over, but it may be any of: " + ", ".join(x["name"] or "—" for x in alls[:15]))
            self.add(bl, kl, "Collections pooled by amount on the day", "review",
                     f"{len(bl)} bank credits and {len(kl)} book receipts for {d:%d-%m-%Y} have the same amounts, but names "
                     "do not agree: " + ", ".join(parts))

    def payment_day_total_pass(self):
        """Office expenses are often booked branch by branch and paid in a few transfers (GST, ESI, PF, a supplier).
        When the vouchers left for a day equal the debits left for that day, or a few of them, they belong together.
        Loan payments are never pooled: a wrong beneficiary must stay visible."""
        banks, books = defaultdict(list), defaultdict(list)
        for i in self.free(self.bank, "out"):
            if not i.get("carried"):
                banks[i["date"]].append(i)
        for i in self.free(self.book, "out"):
            if not i.get("carried") and not i.get("loan_ac") and not i.get("name"):
                books[i["date"]].append(i)
        for d, kl in books.items():
            bl, total = banks.get(d, []), round(sum(k["amount"] for k in kl), 2)
            if not bl:
                continue
            sub = bl if same_amount(sum(b["amount"] for b in bl), total) else \
                ([b for b in bl if same_amount(b["amount"], total)][:1] or find_subset(total, bl))
            if sub and len(sub) + len(kl) > 2:
                self.add(sub, kl, "Expenses agree on the day total", "review",
                         f"{len(kl)} expense vouchers of {d:%d-%m-%Y} = "
                         + " + ".join(f"{b['name']} {b['amount']:,.2f}" for b in sub[:8]) + f" = {total:,.2f}")

    def transfer_group_pass(self):
        """Branch transfers booked in parts, or several transfers of one branch booked as one entry, same day."""
        is_tr = lambda k: not k.get("loan_ac") and OWN_TRANSFER_WORDS.search(clean_name(k.get("narration") or k.get("text") or ""))
        for b in self.free(self.bank, "in"):
            if b.get("channel") == "SWEEP":
                ks = [k for k in self.free(self.book, "in") if k["date"] == b["date"] and is_tr(k)
                      and k["amount"] < b["amount"] - TOL]
                sub = find_subset(b["amount"], ks, max_size=3) if len(ks) >= 2 else None
                if sub:
                    self.add([b], sub, "Branch transfer booked in parts", "review",
                             f"{len(sub)} transfer entries add up to {b['name']}")
        for k in self.free(self.book, "in"):
            if not is_tr(k):
                continue
            by = defaultdict(list)
            for b in self.free(self.bank, "in"):
                if b.get("channel") == "SWEEP" and b["date"] == k["date"] and b["amount"] < k["amount"] - TOL:
                    by[b["name"]].append(b)
            for name, bl in by.items():
                sub = find_subset(k["amount"], bl, max_size=3) if len(bl) >= 2 else None
                if sub:
                    self.add(sub, [k], "Several branch transfers = one entry", "review",
                             f"{len(sub)} transfers from {name} add up to Vchr {k.get('vno')}")
                    break

    def pooled_pass(self):
        """Collections left over after all pairing rules. If, for a date, the unpaired bank
        credits and unpaired book receipts total exactly the same, record them as one pooled
        match (review). Payers are often relatives and branch staff mistype UPI refs, so a
        one-to-one pairing is not provable — but the money agrees to the paisa."""
        banks = defaultdict(list)
        held = defaultdict(list)     # credits from holidays, due in the next working day's book
        books = defaultdict(list)
        for b in self.free(self.bank, "in"):
            if b.get("after_hours") and (b.get("carried") or b.get("opening_line")):
                continue                     # handled below with the day they are booked
            if b["date"] in self.holidays:
                d = b["date"] + timedelta(days=1)
                while d in self.holidays and (d - b["date"]).days < 10:
                    d += timedelta(days=1)
                held[d].append(b)
            elif not b.get("carried"):
                banks[b["date"]].append(b)
        for k in self.free(self.book, "in"):
            if not k.get("carried"):
                books[k["date"]].append(k)
        # after-hours credits of an earlier day (carried, or the first day's opening line): the branch books them
        # on the next working day, so they belong to that day's total
        prev_late = defaultdict(list)
        for b in self.free(self.bank, "in"):
            if b.get("after_hours") and (b.get("carried") or b.get("opening_line")):
                x = b["date"] + timedelta(days=1)
                while x in self.holidays and (x - b["date"]).days < 10:
                    x += timedelta(days=1)
                prev_late[x].append(b)
        for d, kl in books.items():
            day = banks.get(d, [])
            inside = [b for b in day if not b.get("after_hours")]
            late = [b for b in day if b.get("after_hours")]
            pl = prev_late.get(d, [])
            options = []
            for base in (inside, day):
                options += [(base, ""), (base + pl, " (with the previous evening's after-hours credits)"),
                            (base + held.get(d, []), " (with holiday receipts)"),
                            (base + pl + held.get(d, []), " (with holiday and after-hours credits)")]
            seen = set()
            for bl, extra in options:
                sig = frozenset(b["key"] for b in bl)
                if sig in seen or not bl:
                    continue
                seen.add(sig)
                if len(bl) >= 2 and len(kl) >= 2 and same_amount(sum(i["amount"] for i in bl), sum(i["amount"] for i in kl)):
                    total = sum(i["amount"] for i in bl)
                    left = [b for b in late if b not in bl]
                    self.add(bl, kl, "Collections pooled by day total" + extra, "review",
                             f"{len(bl)} bank credits and {len(kl)} book receipts for {d:%d-%m-%Y} could not be "
                             f"paired one-to-one, but both total {total:,.2f}"
                             + (". Includes money received on the preceding holiday." if "holiday" in extra else "")
                             + (". Includes the previous evening's credits after the day-end sweep, booked today."
                                if "after-hours" in extra else "")
                             + (f". {len(left)} credit(s) after the day-end sweep (after banking hours, "
                                f"₹{sum(b['amount'] for b in left):,.2f}) left for the next working day's book."
                                if left else ""))
                    break

    def contra_pass(self):
        """A payment and a receipt of the same amount for the same loan on the same day, both only in the bank book:
        an adjustment inside the ERP that never went through the bank. They cancel each other. Runs after the bank
        lines have been paired, so a real debit or credit has already taken its voucher."""
        for p in self.free(self.book, "out"):
            if not p.get("loan_ac"):
                continue
            hit = [r for r in self.free(self.book, "in") if r.get("loan_ac") == p["loan_ac"]
                   and r["date"] == p["date"] and same_amount(r["amount"], p["amount"])]
            if len(hit) == 1:
                self.add([], [p, hit[0]], "Book adjustment, no bank movement", "review",
                         f"Payment Vchr {p.get('vno')} and receipt Vchr {hit[0].get('vno')} for loan {p['loan_ac']} "
                         "cancel each other in the bank book")

    def gold_sale_pass(self):
        """A jeweller pays by RTGS/NEFT for many gold loans at once; the ERP books one "For loan …" receipt per loan
        through the Interbranch Hub. Pair a credit with a run of consecutive receipts that adds up to it exactly;
        otherwise all such credits of the day with all such receipts, when the two totals are equal."""
        banks, books = defaultdict(list), defaultdict(list)
        for b in self.free(self.bank, "in"):
            if b.get("channel") in ("RTGS", "NEFT") and b["amount"] >= BIG_CREDIT and not b.get("carried"):
                banks[b["date"]].append(b)
        for k in self.free(self.book, "in"):
            if not k.get("carried") and re.match(r"\s*For loan\b", k.get("narration") or "", re.I) \
                    and "interbranch" in (k.get("accounts") or "").lower():
                books[k["date"]].append(k)
        method = "Gold loans closed by one transfer"
        for d, bl in banks.items():
            for b in bl:
                kl = [k for k in books.get(d, []) if k["key"] not in self.used]
                lo, tot = 0, 0.0
                for hi, k in enumerate(kl):
                    tot = round(tot + k["amount"], 2)
                    while tot > b["amount"] + TOL and lo < hi:
                        tot = round(tot - kl[lo]["amount"], 2)
                        lo += 1
                    if same_amount(tot, b["amount"]) and hi > lo:
                        self.add([b], kl[lo:hi + 1], method, "review",
                                 f"{b['name']} paid {b['amount']:,.2f} for {hi + 1 - lo} loan receipts booked one after another")
                        break
            left = [b for b in bl if b["key"] not in self.used]
            kl = [k for k in books.get(d, []) if k["key"] not in self.used]
            total = sum(b["amount"] for b in left)
            if left and len(kl) >= 2 and same_amount(total, sum(k["amount"] for k in kl)):
                self.add(left, kl, method + " (day total)", "review",
                         " + ".join(f"{b['name']} {b['amount']:,.2f}" for b in left)
                         + f" = {len(kl)} loan receipts of {d:%d-%m-%Y}, {total:,.2f}")

    def reference_pass(self, direction):
        """Bank UTR / cheque number found as a whole number in the ERP entry (within the date window)."""
        banks = self.free(self.bank, direction)
        books = self.free(self.book, direction)
        for b in banks:
            refs = [r for r in (b.get("ref"), b.get("cheque")) if r and len(r) >= 6 and r.strip("0")]
            if not refs:
                continue
            for k in books:
                if k["key"] in self.used or not same_amount(b["amount"], k["amount"]) or not self.ok_dates(b, k):
                    continue
                hit = next((r for r in refs if r == k.get("instr_no")
                            or re.search(rf"(?<![0-9]){re.escape(r)}(?![0-9])", k["text"])), None)
                if hit:
                    ok_name = not (b["name"] and k["name"]) or name_score(b["name"], k["name"]) >= PARTIAL
                    self.add([b], [k], "Reference + amount", "strong" if ok_name else "review",
                             f"Ref {hit}" + ("" if ok_name else f" — but names differ: bank '{b['name']}' vs book '{k['name']}'"))
                    break

    def sweep_pass(self, direction):
        """Day-end sweeps between SIB accounts ("TR FROM CHERAI BRANCH"): same amount and the branch
        name appears in the ERP entry (branch column, narration or notes). Spelling variants
        (KALADY/Kaladi, AZHIKODE/Azhicode) are tolerated."""
        banks = [b for b in self.free(self.bank, direction) if b.get("channel") in ("SWEEP", "IB", "CASH")]
        known = {w for name in (*self.branches, *(x.get("branch") or "" for x in self.bank))
                 for w in clean_name(name).split() if len(w) >= 4 and w not in _GENERIC}
        known |= {"".join(w for w in clean_name(n).split() if w not in _GENERIC)
                  for n in (*self.branches, *(x.get("branch") or "" for x in self.bank)) if n}
        known = tuple(sorted(known))
        for b in banks:
            br = clean_name(b.get("branch") or b.get("name"))
            if not br:
                self._typed_transfer(b, direction)
                continue
            cands = []
            for k in self.free(self.book, direction):
                if not same_amount(b["amount"], k["amount"]) or not self.ok_dates(b, k):
                    continue
                hay = clean_name(" ".join([k.get("branch", ""), k.get("text", ""), k.get("name", "")]))
                sc = branch_score(br, hay, known)
                if sc >= 80:
                    cands.append((sc, k))
            if cands:
                cands.sort(key=lambda x: -x[0])
                sc, k = cands[0]
                ambiguous = len(cands) > 1 and cands[1][0] >= sc - 3
                label = {"SWEEP": "Sweep from branch", "IB": "Inter-branch credit", "CASH": "Cash deposit"}[b["channel"]]
                self.add([b], [k], label + " + amount", "review" if ambiguous else "strong",
                         f"{b['branch'] or b['name']}" + (" — another entry has the same amount; confirm" if ambiguous else ""))
            else:
                self._typed_transfer(b, direction)

    def _typed_transfer(self, b, direction):
        """The ERP entry does not name the branch, but says what it is: a day-end sweep is booked as a fund
        transfer ("TRANSFER TO MAIN BRANCH ACCOUNT, A/c: IBV") and a counter deposit as "CASH DEPOSIT".
        Same amount, same kind of entry, and the only such entry on the day → strong."""
        if b["channel"] == "SWEEP":
            kind, label = OWN_TRANSFER_WORDS, ("Day-end sweep to head office" if direction == "out"
                                               else "Sweep from branch") + " + amount"
        elif b["channel"] == "CASH":
            kind, label = CASH_WORDS, "Cash deposit + amount"
        else:
            return
        cands = [k for k in self.free(self.book, direction) if same_amount(b["amount"], k["amount"])
                 and self.ok_dates(b, k) and kind.search(str(k.get("text", "")).upper())]
        same_day = [k for k in cands if k["date"] == b["date"]]
        pick = same_day if len(same_day) == 1 else cands
        if len(pick) == 1:
            self.add([b], pick, label, "strong",
                     f"Bank '{b['text'][:40]}' · ERP '{str(pick[0].get('text', ''))[:40]}' · same amount")

    def jlg_group_pass(self):
        """Joint-liability groups: one member often pays the whole group's instalments in one UPI transfer
        (₹2,920 = 4 members × ₹730). The ERP books one receipt per member, one after another. A bank credit equal
        to a run of consecutive group-loan receipts that includes the payer's own name is that group's payment."""
        books = sorted((k for k in self.free(self.book, "in") if JLG_RE.search(str(k.get("text", "")).upper())),
                       key=lambda k: (k["date"], int(k["vno"]) if str(k.get("vno", "")).isdigit() else 0))
        for b in sorted(self.free(self.bank, "in"), key=lambda x: -x["amount"]):
            if b["key"] in self.used or not b.get("name") or b.get("channel") not in ("UPI", "IMPS", "NEFT", ""):
                continue
            pool = [k for k in books if k["key"] not in self.used and k["date"] == b["date"]]
            hits = []
            for i in range(len(pool)):
                tot = 0.0
                for j in range(i, min(i + 12, len(pool))):
                    tot = round(tot + pool[j]["amount"], 2)
                    if tot > b["amount"] + TOL:
                        break
                    if j > i and same_amount(tot, b["amount"]):
                        run = pool[i:j + 1]
                        best = max(name_score(b["name"], k["name"]) for k in run)
                        if best >= PARTIAL_IN:
                            hits.append((best, run))
            if not hits:
                continue
            hits.sort(key=lambda h: -h[0])
            if len(hits) > 1 and hits[1][0] >= hits[0][0] - 3 and {k["key"] for k in hits[1][1]} != {k["key"] for k in hits[0][1]}:
                continue   # two different groups fit equally well: leave it to the day total
            best, run = hits[0]
            payer = max(run, key=lambda k: name_score(b["name"], k["name"]))
            self.add([b], run, "Group payment (JLG): one credit = several members", "strong" if best >= 85 else "review",
                     f"{b['name']} paid ₹{b['amount']:,.2f} for {len(run)} group members "
                     f"(vouchers {run[0]['vno']}–{run[-1]['vno']}); payer matches member '{payer['name']}'")

    def utr_l4_passes(self):
        """ERP 'Instrument.Det' holds the last 4 digits of the UPI reference."""
        banks = self.free(self.bank, "in")
        books = self.free(self.book, "in")
        # single
        for b in banks:
            l4 = (b.get("ref") or "")[-4:]
            if len(l4) < 4:
                continue
            cands = [k for k in books if k["key"] not in self.used and k.get("l4") == l4
                     and same_amount(b["amount"], k["amount"]) and self.ok_dates(b, k)]
            if cands:
                k = max(cands, key=lambda c: name_score(b["name"], c["name"]))
                sc = name_score(b["name"], k["name"])
                if sc >= PARTIAL_IN or len(cands) == 1 and sc >= 50:
                    self.add([b], [k], "UTR last-4 + amount", "strong", f"UTR …{l4}")
                else:
                    self.add([b], [k], "UTR last-4 + amount", "review",
                             f"UTR …{l4} agrees but payer '{b['name']}' vs borrower '{k['name']}' — likely a "
                             "relative paying; confirm")
        # group: one UPI paying several loans, all booked with the same last-4
        books = self.free(self.book, "in")
        groups = defaultdict(list)
        for k in books:
            if k.get("l4"):
                groups[(k["l4"], k["date"])].append(k)
        for b in self.free(self.bank, "in"):
            l4 = (b.get("ref") or "")[-4:]
            for (gl4, gdate), members in groups.items():
                if gl4 != l4 or days_apart(b["date"], gdate) > self.window:
                    continue
                members = [m for m in members if m["key"] not in self.used]
                if len(members) < 2:
                    continue
                if same_amount(sum(m["amount"] for m in members), b["amount"]):
                    self.add([b], members, "UTR last-4 + group total", "strong",
                             f"UTR …{l4} covers {len(members)} loan entries")
                    break
                sub = find_subset(b["amount"], members, max_size=len(members), max_items=16)
                if sub:
                    self.add([b], sub, "UTR last-4 + part of group", "strong",
                             f"UTR …{l4} covers {len(sub)} of {len(members)} entries with that last-4")
                    break

    def group_passes(self, direction):
        """One bank line = several book lines, and the reverse. Always 'review'."""
        # A) one bank line -> several book lines (same payer/reference, or same l4 in book)
        for b in sorted(self.free(self.bank, direction), key=lambda x: -x["amount"]):
            books = [k for k in self.free(self.book, direction) if self.ok_dates(b, k)
                     and k["amount"] < b["amount"] - TOL]
            related = [k for k in books if name_score(b["name"], k["name"]) >= GROUP_NAME]
            sub = find_subset(b["amount"], related) if len(related) >= 2 else None
            if sub:
                self.add([b], sub, "One bank line = several book entries (same name)", "review",
                         f"{len(sub)} book entries for '{b['name']}' add up to this bank line")
                continue
            # same l4 cluster in book (group leader pays for members). A last-4 typed against
            # 3+ different borrowers with no bank credit ending in it is a placeholder, not evidence.
            clusters = defaultdict(list)
            for k in books:
                if k.get("l4"):
                    clusters[k["l4"]].append(k)
            for l4, members in clusters.items():
                if len(members) < 2 or l4 in self.placeholder_refs():
                    continue
                sub = find_subset(b["amount"], members, max_size=len(members), max_items=16)
                if sub:
                    self.add([b], sub, "One bank line = several book entries (same ref in book)", "review",
                             f"{len(sub)} entries booked with ref …{l4} add up to this bank line; "
                             f"payer in bank: '{b['name']}'")
                    break
        # B) one book line -> several bank lines from the same party (paid in instalments)
        for k in sorted(self.free(self.book, direction), key=lambda x: -x["amount"]):
            banks = [b for b in self.free(self.bank, direction) if self.ok_dates(b, k)
                     and b["amount"] < k["amount"] - TOL and name_score(b["name"], k["name"]) >= STRONG]
            sub = find_subset(k["amount"], banks, max_size=4) if len(banks) >= 2 else None
            if sub:
                self.add(sub, [k], "Several bank lines = one book entry (same name)", "review",
                         f"{len(sub)} bank lines from '{k['name']}' add up to this book entry")

    def nach_pass(self):
        """NACH settlement: the bank credits one batch (ICICI "TPSL-…-NACH5705") for many EMIs, which the ERP
        books one by one, usually in a separate NACH bank book. Bank credit = sum of those book receipts."""
        bank_refs = {re.sub(r"\D", "", b.get("ref") or "") for b in self.bank if b.get("ref")}
        for b in sorted(self.free(self.bank, "in"), key=lambda x: -x["amount"]):
            if b.get("channel") != "NACH" or b["key"] in self.used:
                continue
            cands = [k for k in self.free(self.book, "in") if days_apart(b["date"], k["date"]) <= 3
                     and not (k.get("instr_no") and k["instr_no"] in bank_refs)]
            groups = defaultdict(list)
            for k in cands:
                groups[(k.get("book_no", 1), k["date"])].append(k)
            whole = [g for g in groups.values() if same_amount(sum(k["amount"] for k in g), b["amount"])]
            if len(whole) == 1:
                g = whole[0]
                self.add([b], g, "NACH settlement = bank book entries", "strong",
                         f"{len(g)} NACH receipt(s) in {g[0].get('book_name') or 'the bank book'} add up to this credit")
                continue
            sub = find_subset(b["amount"], cands, max_size=12, max_items=40)
            if sub:
                self.add([b], sub, "NACH settlement = bank book entries (partial)", "review",
                         f"{len(sub)} receipt(s) add up to this NACH credit; other NACH entries remain — confirm the split")

    def renewal_pass(self):
        """Loan renewal settled net: the ERP books the new loan in full as a payment and the amount adjusted to the
        old loan as a receipt, while only the balance moves through the bank.

          new loan > old loan:  bank debit  = new loan payment − receipt(s) of the same customer
          old loan > new loan:  bank credit = receipt(s) − new loan payment
          equal:                nothing reaches the bank

        Both vouchers are on the same day, with exactly the same customer name; the bank line is the same person
        (strong name rule) and may arrive some days after the vouchers, because direct payments are debited the next
        working day; and the receipt is not itself a bank credit (its UPI ref is on none). When one combination fits,
        it is adjusted without asking and only noted; when several fit, a person confirms."""
        from .parsers import inr
        bank_in_l4 = {(x.get("ref") or "")[-4:] for x in self.bank if x["dir"] == "in" and x.get("ref")}
        squash = lambda n: clean_name(n).replace(" ", "")
        by_name = defaultdict(list)
        for r in self.free(self.book, "in"):
            if r.get("name") and not (r.get("l4") and r["l4"] in bank_in_l4):
                by_name[(r["date"], squash(r["name"]))].append(r)
        pays = [p for p in self.free(self.book, "out") if p.get("name") and (p["date"], squash(p["name"])) in by_name]

        def closing(p):
            """Receipts that can be the old loan's side of p; a fee on the new loan itself may be deducted too."""
            return [r for r in by_name[(p["date"], squash(p["name"]))] if r["key"] not in self.used]

        def other_loan(p, sub):
            return any(not (p.get("loan_ac") and r.get("loan_ac") == p["loan_ac"]) for r in sub)

        def label(i):
            return f"₹{inr(i['amount'])} (Vchr {i['vno']}" + (f", loan {i['loan_ac']}" if i.get("loan_ac") else "") + ")"

        def in_time(b, p):
            return p["date"] <= b["date"] and (b["date"] - p["date"]).days <= self.window

        def settle(bank_items, found, note_fn):
            p, sub, dup = found[0]
            ambiguous = len(found) > 1 or dup
            self.add(bank_items, [p, *sub], "Renewal — net settled" + (" (ambiguous)" if ambiguous else ""),
                     "review" if ambiguous else "strong",
                     note_fn(p, " + ".join(label(r) for r in sub))
                     + (" — more than one combination fits; confirm the right one" if ambiguous else ""))

        for b in sorted(self.free(self.bank, "out"), key=lambda x: (x["date"], -x["amount"])):
            if not b.get("name"):
                continue
            found = []
            for p in pays:
                if p["key"] in self.used or not in_time(b, p) or p["amount"] <= b["amount"] + TOL:
                    continue
                # the bank cut or expanded the initials: the exact net amount still says it, but a person confirms
                loose = not strong_name(b["name"], p["name"])
                if loose and not (p["date"] == b["date"] and len(clean_name(b["name"]).split()[0:1][0] if clean_name(b["name"]) else "") >= 4
                                  and clean_name(b["name"]).split()[0] == (clean_name(p["name"]).split() or [""])[0]):
                    continue
                closes = closing(p)
                target = round(p["amount"] - b["amount"], 2)
                one = [r for r in closes if same_amount(r["amount"], target) and other_loan(p, [r])]
                sub = [one[0]] if one else find_subset(target, closes, max_size=3)
                if sub and other_loan(p, sub):
                    found.append((p, sub, len(one) > 1 or loose))
            if found:
                settle([b], found, lambda p, parts, b=b: f"{p['name']}: new loan {label(p)} − adjusted to old loan {parts} "
                                                         f"= ₹{inr(b['amount'])} paid by bank on {b['date']:%d-%m-%Y}")

        for b in sorted(self.free(self.bank, "in"), key=lambda x: (x["date"], -x["amount"])):
            if not b.get("name"):
                continue
            # a receipt booked for exactly this credit is an ordinary collection, not a renewal
            if any(same_amount(r["amount"], b["amount"]) and self.ok_dates(b, r) for r in self.free(self.book, "in")):
                continue
            found = []
            for p in pays:
                if p["key"] in self.used or not in_time(b, p) or not strong_name(b["name"], p["name"]):
                    continue
                target = round(p["amount"] + b["amount"], 2)
                one = [r for r in closing(p) if same_amount(r["amount"], target) and other_loan(p, [r])]
                if one:
                    found.append((p, [one[0]], len(one) > 1))
            if found:
                settle([b], found, lambda p, parts, b=b: f"{p['name']}: old loan closed {parts} − new loan {label(p)} "
                                                         f"= ₹{inr(b['amount'])} received by bank on {b['date']:%d-%m-%Y}")

    def renewal_nil_pass(self):
        """New loan and old loan for exactly the same amount: nothing passes through the bank. Last of the payment and
        receipt rules, so a real debit or credit has already taken its own voucher."""
        squash = lambda n: clean_name(n).replace(" ", "")
        for p in self.free(self.book, "out"):
            if not p.get("name") or not p.get("loan_ac"):
                continue
            hit = [r for r in self.free(self.book, "in") if r["date"] == p["date"] and same_amount(r["amount"], p["amount"])
                   and r.get("name") and squash(r["name"]) == squash(p["name"])
                   and r.get("loan_ac") and r["loan_ac"] != p["loan_ac"]]
            if len(hit) == 1:
                self.add([], [p, hit[0]], "Renewal — net settled", "strong",
                         f"{p['name']}: new loan {p['loan_ac']} (Vchr {p.get('vno')}) fully adjusted to old loan "
                         f"{hit[0]['loan_ac']} (Vchr {hit[0].get('vno')}), {p['amount']:,.2f}; nothing through the bank")

    def agency_charge_pass(self):
        """TECHPROCESS debits are small agency charges, one line per branch. The ERP books them as one expense
        voucher that names the agency: pair it with a run of consecutive open charges that adds up to it exactly."""
        # the branches book them one by one the same day as LABOUR RENEWAL
        for b in self.free(self.bank, "out"):
            if is_agency_charge(b):
                k = next((k for k in self.free(self.book, "out") if k["date"] == b["date"] and same_amount(k["amount"], b["amount"])
                          and LABOUR_WORDS.search(k.get("narration") or k.get("text") or "")), None)
                if k:
                    self.add([b], [k], "Labour renewal (TECHPROCESS)", "strong", f"Booked as labour renewal in Vchr {k.get('vno')}")
        charges = sorted((b for b in self.free(self.bank, "out") if is_agency_charge(b)),
                         key=lambda b: (b["date"], b.get("row_no") or 0))
        for k in self.free(self.book, "out"):
            if not AGENCY_CHARGE.search(" ".join(str(k.get(x) or "") for x in ("text", "accounts", "narration", "notes"))):
                continue
            cl = [b for b in charges if b["key"] not in self.used]
            lo, tot = 0, 0.0
            for hi, b in enumerate(cl):
                tot = round(tot + b["amount"], 2)
                while tot > k["amount"] + TOL and lo < hi:
                    tot = round(tot - cl[lo]["amount"], 2)
                    lo += 1
                if same_amount(tot, k["amount"]):
                    run = cl[lo:hi + 1]
                    self.add(run, [k], "Agency charges booked together", "strong",
                             f"{len(run)} TECHPROCESS charge(s), {run[0]['date']:%d-%m-%Y} to {run[-1]['date']:%d-%m-%Y}, "
                             f"booked in Vchr {k.get('vno')}")
                    break

    def unique_amount_pass(self, direction, min_amount=0.0, same_day_only=False):
        """Only one bank and one book line left with this amount (within the date window).
        Strong when the bank's name is written in the book narration (e.g. 'PAID TO MATHEW P J'),
        or the credit is a transfer between the company's own accounts; otherwise Verify."""
        banks = [b for b in self.free(self.bank, direction) if b["amount"] >= min_amount]
        books = [k for k in self.free(self.book, direction) if k["amount"] >= min_amount]
        bank_by = defaultdict(list)
        book_by = defaultdict(list)
        for b in banks:
            bank_by[round(b["amount"], 2)].append(b)
        for k in books:
            book_by[round(k["amount"], 2)].append(k)
        for amt, bl in bank_by.items():
            kl = book_by.get(amt, [])
            if len(bl) == 1 and len(kl) == 1 and self.ok_dates(bl[0], kl[0]) \
                    and not bl[0].get("carried") and not kl[0].get("carried"):
                b, k = bl[0], kl[0]
                same_day = b["date"] == k["date"]
                if same_day_only and not same_day:
                    continue
                why = named_in_narration(b, k) if b["amount"] >= BIG_CREDIT else ""
                if why:
                    kind = "Own-account transfer" if why.startswith("Transfer") else "Amount + name in narration"
                    self.add([b], [k], kind + (" (unique on the day)" if same_day else " (unique in window)"),
                             "strong", why)
                    continue
                self.add([b], [k], "Amount only (unique " + ("on the day)" if same_day else "in window)"), "review",
                         f"Names differ — bank '{b['name'] or b['text'][:40]}' vs book "
                         f"'{k['name'] or k.get('narration', '')[:40]}'. Verify.")


OWN_TRANSFER_WORDS = re.compile(r"\b(TRANSFER\w*|TRANSFERED|TRF|MAIN BRANCH|HEAD OFFICE|IBV|FUND)\b")
CASH_WORDS = re.compile(r"\bCASH\b")
JLG_RE = re.compile(r"\bJLG")
BIG_CREDIT = 100000.0   # ₹1 lakh: above this a one-of-a-kind amount on the day is a fund movement, not an EMI
OWN_COMPANY = re.compile(r"\bFREEMEN\b")
TRANSFER_WORDS = re.compile(r"\b(TRANSFER\w*|TRANSFERED|TRF|SIB\s*1113|FUND|INTER\s*BANK)\b")


def named_in_narration(b: dict, k: dict) -> str:
    """Evidence beyond the amount for a large one-of-a-kind pair, or '' if none."""
    hay = clean_name(" ".join([k.get("name") or "", k.get("narration") or "", k.get("text") or ""]))
    words = set(hay.split())
    toks = [t for t in clean_name(b.get("name") or "").split() if len(t) >= 3]
    if toks and all(t in words for t in toks) and not OWN_COMPANY.search(clean_name(b.get("name") or "")):
        return f"Bank name '{b['name']}' appears in the book narration"
    if b["dir"] == "in" and OWN_COMPANY.search(clean_name(b.get("name") or b.get("text") or "")) \
            and TRANSFER_WORDS.search(hay):
        return "Transfer from the company's own account; the book entry is a fund transfer of the same amount"
    return ""


# ---------------------------------------------------------------------------- flags

SEV_ORDER = {"critical": 0, "high": 1, "medium": 2, "info": 3}


def _day_label(d, holidays=(), names=None) -> str:
    names = names or {}
    if d.weekday() == 6:
        tag = " (Sunday)"
    elif d in names:
        tag = f" ({names[d] or 'bank holiday'})"
    elif d in holidays:
        tag = " (holiday)"
    else:
        tag = ""
    return f"{d:%a %d-%m-%Y}{tag}"


def next_working_day(d, as_of, holidays):
    """First reconciled day after `d` (up to `as_of`) that was not a holiday, or None if not reached yet."""
    x = d + timedelta(days=1)
    while x <= as_of:
        if x not in holidays:
            return x
        x += timedelta(days=1)
    return None


def working_days_between(d, as_of, holidays) -> int:
    return sum(1 for n in range(1, (as_of - d).days + 1) if d + timedelta(days=n) not in holidays)


def build_flags(bank: list[dict], book: list[dict], matches: list[dict], account_type: str,
                as_of, aged_days: int = 3, holidays=frozenset(), holiday_names=None) -> list[dict]:
    from .parsers import inr
    names = dict(holiday_names or {})

    def day_label(d, holidays=()):          # noqa: F811 — adds the bank holiday's name
        return _day_label(d, holidays, names)

    flags: list[dict] = []
    matched = {k for m in matches for k in (*m["bank"], *m["book"])}
    byk = {i["key"]: i for i in (*bank, *book)}

    def f(sev, code, title, detail, keys=()):
        flags.append({"severity": sev, "code": code, "title": title, "detail": detail, "keys": list(keys)})

    # unmatched lines
    waiting = defaultdict(list)          # holiday date -> credits waiting for the next working day's book
    charges = [b for b in bank if b["key"] not in matched and account_type != "collection" and is_agency_charge(b)]
    if charges:
        f("medium", "AGENCY_CHARGES", f"{len(charges)} TECHPROCESS charge(s), ₹{inr(sum(b['amount'] for b in charges))}, "
          "not matched to a voucher",
          f"Agency charges debited by the bank from {min(b['date'] for b in charges):%d-%m-%Y} to "
          f"{max(b['date'] for b in charges):%d-%m-%Y}, with no voucher of the same amount on the same day. They are "
          "usually booked by the branches as LABOUR RENEWAL: look for that voucher under another date or amount before "
          "passing a new one.",
          [b["key"] for b in charges])
    charge_keys = {b["key"] for b in charges}
    for b in bank:
        if b["key"] in matched or b["key"] in charge_keys:
            continue
        if b["date"] in holidays:
            hol = day_label(b["date"], holidays)
            nwd = next_working_day(b["date"], as_of, holidays)
            ref = f" · UTR {b['ref']}" if b.get("ref") else ""
            who_ = b["name"] or b["text"][:60]
            if nwd:
                if b["dir"] == "in":
                    f("critical", "HOLIDAY_RECEIPT_NOT_BOOKED",
                      "Received on a holiday, not booked on the next working day",
                      f"Fund reflected in the account on {hol} · ₹{inr(b['amount'])} · {who_}{ref}. "
                      f"Not found in the bank book of {nwd:%a %d-%m-%Y}. Find which branch received it and why it "
                      "was not posted.", [b["key"]])
                else:
                    f("critical", "HOLIDAY_DEBIT_NOT_BOOKED",
                      "Debited on a holiday, not booked on the next working day",
                      f"Money left the account on {hol} · ₹{inr(b['amount'])} · {who_}{ref}. "
                      f"Not found in the bank book of {nwd:%a %d-%m-%Y}.", [b["key"]])
            elif b["dir"] == "in":
                waiting[b["date"]].append(b)
            else:
                f("high", "HOLIDAY_DEBIT_PENDING", "Debited on a holiday: must be booked on the next working day",
                  f"Money left the account on {hol} · ₹{inr(b['amount'])} · {who_}{ref}. Branches are closed, so it "
                  "is held until the next working day's bank book; if it is not there it turns Critical.", [b["key"]])
            continue
        # Timing: what reaches the bank after the branch closes (or is booked by the ERP next morning) is posted the
        # next working day. On its own day it is a warning; still open after the next working day's book → escalate.
        bage = working_days_between(b["date"], as_of, holidays) if holidays else (as_of - b["date"]).days
        who_ = b["name"] or b["text"][:60]
        # a debit from a collection account is never routine (only sweeps leave it): Critical at once
        if bage == 0 and not (b["dir"] == "out" and account_type == "collection"):
            if b["dir"] == "out":
                f("medium", "TIMING_BANK_DEBIT", "Bank debit not yet in the bank book: to be booked next working day",
                  f"{b['date']:%d-%m-%Y} · ₹{inr(b['amount'])} · {who_}. Treated as a timing difference. If it is not in "
                  "the next working day's bank book it turns Critical.", [b["key"]])
            elif b.get("after_hours"):
                f("medium", "TIMING_BANK_CREDIT", "Credited after the day-end sweep (after banking hours): "
                  "to be booked next working day",
                  f"{b['date']:%d-%m-%Y} · ₹{inr(b['amount'])} · {who_}. The bank added it to this day's statement after "
                  "the money was swept to head office, so the branch books it the next working day. If it is not in "
                  "the next working day's bank book it turns High.", [b["key"]])
            else:
                f("medium", "TIMING_BANK_CREDIT", "Bank credit not yet in the bank book: to be booked next working day",
                  f"{b['date']:%d-%m-%Y} · ₹{inr(b['amount'])} · {who_}. Treated as a timing difference. If it is not in "
                  "the next working day's bank book it turns High.", [b["key"]])
            continue
        late_ = f" · first seen {b['date']:%d-%m-%Y}, not booked by the next working day"
        if b["dir"] == "out":
            what = "Outflow from collection account" if account_type == "collection" else "Bank debit"
            f("critical", "BANK_DEBIT_NOT_IN_BOOK", f"{what} not recorded in bank book",
              f"{b['date']:%d-%m-%Y} · ₹{inr(b['amount'])} · {who_}{late_}", [b["key"]])
        else:
            f("high", "BANK_CREDIT_NOT_IN_BOOK", "Credit in bank not posted in bank book",
              f"{b['date']:%d-%m-%Y} · ₹{inr(b['amount'])} · {who_}{late_}", [b["key"]])
    for d, bs in sorted(waiting.items()):
        f("info", "HOLIDAY_RECEIPTS_PENDING",
          f"{len(bs)} receipt(s) on {day_label(d, holidays)} waiting for the next working day's bank book",
          f"₹{inr(sum(b['amount'] for b in bs))} reflected in the account on {day_label(d, holidays)}, when branches "
          "were closed. They are matched against the next working day's bank book; any still missing then is "
          "flagged Critical.", [b["key"] for b in bs])
    for k in book:
        if k["key"] in matched:
            continue
        age = working_days_between(k["date"], as_of, holidays) if holidays else (as_of - k["date"]).days
        aged = f" · open {age} working day(s)" if age else ""
        if age == 0:  # booked today, reaches the bank next working day (after cut-off, cheque, cash deposit)
            f("medium", "TIMING_BOOK_PAYMENT" if k["dir"] == "out" else "TIMING_BOOK_RECEIPT",
              ("Payment in bank book not yet debited by bank" if k["dir"] == "out"
               else "Receipt in bank book not yet credited by bank") + ": expected next working day",
              f"Vchr {k['vno']} · {k['date']:%d-%m-%Y} · ₹{inr(k['amount'])} · {k['name']}. Treated as a timing "
              "difference. If the bank does not show it on the next working day it turns High.", [k["key"]])
            continue
        if k["dir"] == "out":
            f("critical" if age >= aged_days else "high", "BOOK_PAYMENT_NOT_IN_BANK",
              "Payment in bank book not debited by bank" + (" (aged)" if age >= aged_days else ""),
              f"Vchr {k['vno']} · {k['date']:%d-%m-%Y} · ₹{inr(k['amount'])} · {k['name']}{aged}", [k["key"]])
        else:
            f("critical" if age >= aged_days else "high", "BOOK_RECEIPT_NOT_IN_BANK",
              "Receipt in bank book not credited by bank" + (" (aged)" if age >= aged_days else ""),
              f"Vchr {k['vno']} · {k['date']:%d-%m-%Y} · ₹{inr(k['amount'])} · {k['name']}{aged}", [k["key"]])

    # weak matches: on payments money may have gone to the wrong person
    renewals = [m for m in matches if m["method"].startswith("Renewal") and "(ambiguous)" not in m["method"]
                and any(x in byk for x in (*m["bank"], *m["book"]))]
    if renewals:
        f("info", "RENEWALS_ADJUSTED", f"{len(renewals)} loan renewal(s) adjusted automatically",
          "Only the balance moved through the bank; the rest was adjusted to the old loan in the bank book. No action "
          "needed. " + " | ".join(m["note"] for m in renewals), [x for m in renewals for x in (*m["bank"], *m["book"])])
    pooled_out = [m for m in matches if m["method"] in ("Same amount and count on the day", "Expenses agree on the day total")
                  and any(byk[x]["dir"] == "out" for x in m["bank"] if x in byk)]
    if pooled_out:
        f("medium", "PAYMENTS_POOLED", f"{len(pooled_out)} group(s) of payments agree on amount and day, not on name",
          "The money agrees, but the vouchers do not name who was paid. Spot-check: "
          + " | ".join(m["note"] for m in pooled_out), [x for m in pooled_out for x in (*m["bank"], *m["book"])])
    pooled_ids = {id(m) for m in pooled_out}
    soft_in = []
    for m in matches:
        if m["confidence"] != "review" or id(m) in pooled_ids:
            continue
        items = [byk[x] for x in (*m["bank"], *m["book"]) if x in byk]
        if not items:
            continue
        direction = items[0]["dir"]
        amt = sum(byk[x]["amount"] for x in m["bank"] if x in byk)
        if m["method"].startswith("Voucher deleted"):
            f("high", "BOOK_VOUCHER_REMOVED", "Voucher deleted or changed in the ERP after its day was reconciled",
              m["note"] + ". Find out who changed it and why.", [*m["bank"], *m["book"]])
            continue
        if m["method"].startswith("Renewal"):
            if "(ambiguous)" not in m["method"]:
                continue
            f("high", "RENEWAL_NETTED",
              "Loan renewal settled net — verify",
              f"{m['note']}. Confirm the old loan was closed and the new loan paid the balance.",
              [*m["bank"], *m["book"]])
            continue
        if m["method"].startswith("Collections pooled"):
            f("medium", "POOLED_COLLECTIONS", "Collections agree only on the day total",
              f"₹{inr(amt)} · {m['note']}. Open the Collections tab to review them.",
              [*m["bank"], *m["book"]])
            continue
        sev = "medium" if direction == "out" else "info"
        if direction == "out" and m["method"].startswith("Amount only"):
            sev = "high"
        if "(ambiguous)" in m["method"]:
            sev = "high" if direction == "out" else "medium"
        if direction == "in" and sev == "info":
            soft_in.append((m, amt))
            continue
        title = ("Payment matched but beneficiary name differs — verify" if direction == "out"
                 else "Collection matched on partial evidence — verify")
        f(sev, "REVIEW_MATCH", title, f"₹{inr(amt)} · {m['method']} · {m['note']}", [*m["bank"], *m["book"]])
    if soft_in:
        kinds = defaultdict(int)
        for m, _ in soft_in:
            kinds[m["method"]] += 1
        f("info", "REVIEW_COLLECTIONS", f"{len(soft_in)} collection(s) matched on partial evidence",
          f"₹{inr(sum(a for _, a in soft_in))} in total — "
          + "; ".join(f"{n} × {k}" for k, n in sorted(kinds.items(), key=lambda x: -x[1]))
          + ". Usually a relative paying for the borrower. Spot-check in the Collections tab → 'Only items to verify'.",
          [x for m, _ in soft_in for x in (*m["bank"], *m["book"])])

    # entries dated on a Sunday or a listed bank holiday: branches are closed, so they were most likely back-dated
    closed = defaultdict(list)
    for k in book:
        if not k.get("carried") and (k["date"].weekday() == 6 or k["date"] in names):
            closed[k["date"]].append(k)
    for d, ks in sorted(closed.items()):
        rc = sum(k["amount"] for k in ks if k["dir"] == "in")
        pm = sum(k["amount"] for k in ks if k["dir"] == "out")
        sunday = d.weekday() == 6
        f("high", "BOOK_ENTRY_ON_SUNDAY" if sunday else "BOOK_ENTRY_ON_HOLIDAY",
          f"{len(ks)} bank book entr(ies) dated {day_label(d, holidays)}",
          f"Branches are closed on {'Sundays' if sunday else 'bank holidays'}, so these were probably posted later "
          f"and back-dated. Receipts ₹{inr(rc)}, payments ₹{inr(pm)}: "
          + ", ".join(f"Vchr {k['vno']} {k['name']}" for k in ks[:8]) + ". Check who posted them and when.",
          [k["key"] for k in ks])

    # vouchers posted in the ERP after their day was already reconciled (found by the back-dated check)
    late = [k for k in book if k.get("backdated") and not k.get("carried")]
    if late:
        f("high", "BOOK_BACKDATED_POSTED",
          f"{len(late)} voucher(s) posted in the ERP after their day was reconciled",
          f"₹{inr(sum(k['amount'] for k in late))} dated on or before {late[0].get('posted_after') or 'an earlier day'}: "
          + ", ".join(f"Vchr {k['vno']} {k['date']:%d-%m} {k['name'] or k.get('narration', '')[:25]} ₹{inr(k['amount'])}"
                      for k in late[:8])
          + ". Branches should post entries on the day; check who back-dated them.", [k["key"] for k in late])

    # how receipts that arrived on a holiday were booked: the ERP instrument date should be the bank date
    hol_in = []
    for m in matches:
        bs = [byk[x] for x in m["bank"] if x in byk]
        ks = [byk[x] for x in m["book"] if x in byk]
        if bs and ks and bs[0]["dir"] == "in" and any(b["date"] in holidays for b in bs):
            hol_in.append((bs, ks))
    if hol_in:
        by_day = defaultdict(lambda: {"n": 0, "amt": 0.0, "ok": 0, "wrong": [], "none": 0, "booked": set()})
        for bs, ks in hol_in:
            hd = min(b["date"] for b in bs)
            g = by_day[hd]
            g["n"] += len(bs)
            g["amt"] += sum(b["amount"] for b in bs)
            for k in ks:
                g["booked"].add(k["date"])
                idt = k.get("instr_date") or ""
                if not idt:
                    g["none"] += 1
                elif idt == hd.isoformat():
                    g["ok"] += 1
                else:
                    g["wrong"].append(k)
        for hd, g in sorted(by_day.items()):
            booked = ", ".join(f"{x:%a %d-%m}" for x in sorted(g["booked"]))
            parts = [f"{g['ok']} entr(ies) carry the correct instrument date {hd:%d-%m-%Y}"]
            if g["wrong"]:
                parts.append(f"{len(g['wrong'])} carry a different date ("
                             + ", ".join(f"Vchr {k['vno']} {k['name']} Dt. {k['instr_date']}" for k in g["wrong"][:6]) + ")")
            if g["none"]:
                parts.append(f"{g['none']} have no instrument date")
            f("medium" if g["wrong"] else "info", "HOLIDAY_RECEIPTS_BOOKED",
              f"{g['n']} receipt(s) of {day_label(hd, holidays)} booked on {booked}",
              f"₹{inr(g['amt'])} reflected in the account on {day_label(hd, holidays)} and booked on {booked}. "
              + "; ".join(parts) + ".",
              [x for bs, ks in hol_in if min(b["date"] for b in bs) == hd for x in (*[b["key"] for b in bs], *[k["key"] for k in ks])])

    # transaction-ID check: the last 4 digits staff type in the ERP (Instrument.Det) must be the bank's transaction ID
    placeholder = set()
    _seen = defaultdict(set)
    for k in book:
        if k["dir"] == "in" and k.get("l4"):
            _seen[(k["l4"], k["date"])].add(clean_name(k["name"]))
    _bank_l4 = {re.sub(r"\D", "", b.get("ref") or "")[-4:] for b in bank if b["dir"] == "in"}
    placeholder = {l4 for (l4, _), ns in _seen.items() if len(ns) >= 3 and l4 not in _bank_l4}
    verified = checked = 0
    mism = []
    for m in matches:
        bs = [byk[x] for x in m["bank"] if x in byk]
        ks = [byk[x] for x in m["book"] if x in byk]
        if not bs or not ks or bs[0]["dir"] != "in" or m["method"].startswith(("NACH", "Sweep", "Inter-branch", "Cash", "Voucher deleted", "Collections pooled")):
            continue
        b_ids = [re.sub(r"\D", "", b.get("ref") or "") for b in bs]
        b_ids = [x for x in b_ids if len(x) >= 4]
        k_ids = [(k, k.get("instr_no") or "") for k in ks if k.get("instr_no") and k.get("l4") not in placeholder]
        if not b_ids or not k_ids:
            continue
        checked += 1
        bad = [(k, i) for k, i in k_ids if not any(x.endswith(i) or x[-4:] == i[-4:] for x in b_ids)]
        if bad:
            mism.append((m, bs, bad))
        else:
            verified += 1
    # Dynamic UPI QR codes and payment apps often show the customer a different number from the bank's UTR,
    # so a different last-4 is not an exception: one information line lists them for reference (decided 21-11-2026).
    if checked:
        f("info", "TXN_ID_CHECK", f"Transaction ID agreed on {verified} of {checked} matched collection(s)",
          "For every collection with a transaction ID on both sides, the last 4 digits typed in the ERP were compared "
          f"with the bank's UTR. {len(mism)} differ, which is normal with dynamic UPI and is not treated as an exception"
          + (": " + "; ".join(f"{bs[0]['name'] or '—'} ₹{inr(sum(b['amount'] for b in bs))} (bank …"
                              f"{(bs[0].get('ref') or '')[-4:]}, ERP …{bad[0][1][-4:]})" for m, bs, bad in mism[:15])
             + (f"; and {len(mism) - 15} more" if len(mism) > 15 else "") + "." if mism else "."),
          [k for m, bs, bad in mism for k in (*m["bank"], *m["book"])])

    # returned disbursals: the borrower was NOT paid, whatever the matching says
    for b in bank:
        if b.get("channel") == "RAP-REV" and not b.get("carried"):
            f("high", "RAP_RETURNED", "Disbursal returned by the bank (RAP-REV)",
              f"{b['date']:%d-%m-%Y} · ₹{inr(b['amount'])} · {b['name']} · ref {b.get('ref','')}. The borrower did not "
              "receive this payment: confirm the loan is reversed or re-paid, and the bank book shows the return.",
              [b["key"]])

    # collection account: every outflow is listed
    if account_type == "collection":
        outs = [b for b in bank if b["dir"] == "out" and not b.get("carried")]
        if len(outs) > 1:
            f("medium", "COLLECTION_MULTI_OUT", "More than one outflow from collection account",
              f"{len(outs)} debits today totalling ₹{inr(sum(b['amount'] for b in outs))}. "
              "Only the day-end sweep is expected.", [b["key"] for b in outs])
        for b in outs:
            if b["key"] in matched:
                f("info", "COLLECTION_OUT", "Outflow from collection account (recorded in book)",
                  f"₹{inr(b['amount'])} · {b['text'][:70]}", [b["key"]])
    else:
        non_api = [b for b in bank if b["dir"] == "out" and not b.get("carried") and b.get("channel") != "RAP"]
        if non_api:
            f("info", "NON_API_DEBIT", f"{len(non_api)} debit(s) without the RAP (bank API) prefix",
              "Usually a truncated bank narration; check they were genuine API disbursals: "
              + ", ".join(f"{b['name']} ₹{inr(b['amount'])}" for b in non_api[:8]),
              [b["key"] for b in non_api])

    # duplicate disbursal checks
    by_loan = defaultdict(list)
    for k in book:
        if k["dir"] == "out" and k.get("loan_ac"):
            by_loan[k["loan_ac"]].append(k)
    for loan, ks in by_loan.items():
        if len(ks) > 1:
            f("high", "DUP_LOAN_PAYMENT", "Same loan account paid more than once",
              f"Loan A/c {loan} · {len(ks)} payments: " + ", ".join(f"Vchr {k['vno']} ₹{inr(k['amount'])}" for k in ks),
              [k["key"] for k in ks])
    by_ben = defaultdict(list)
    for b in bank:
        if b["dir"] == "out" and not b.get("carried"):
            by_ben[(clean_name(b["name"]), round(b["amount"], 2))].append(b)
    for (nm, amt), bs in by_ben.items():
        if nm and len(bs) > 1:
            f("high", "DUP_BANK_PAYMENT", "Same beneficiary and amount debited more than once",
              f"{nm} · ₹{inr(amt)} × {len(bs)}", [b["key"] for b in bs])

    # data-entry quality in ERP instrument field
    by_l4 = defaultdict(set)
    nach_keys = {x for m in matches if m["method"].startswith("NACH") for x in m["book"]}
    for k in book:
        if k["dir"] == "in" and k.get("l4") and not k.get("carried") and k["key"] not in nach_keys:
            by_l4[(k["l4"], k["date"])].add(clean_name(k["name"]))
    bank_l4 = {(b.get("ref") or "")[-4:] for b in bank if b["dir"] == "in"}
    for (l4, d), names in by_l4.items():
        if len(names) >= 3 and l4 not in bank_l4:
            f("info", "DATA_ENTRY_REF", f"UPI ref '…{l4}' typed against {len(names)} different borrowers",
              "No bank credit ends in these digits — looks like a placeholder. Borrowers: "
              + ", ".join(sorted(names)[:8]), [k["key"] for k in book if k.get("l4") == l4 and k["date"] == d])
    no_ref = [k for k in book if k["dir"] == "in" and not k.get("l4") and not k.get("carried")]
    if no_ref:
        f("info", "DATA_ENTRY_NOREF", f"{len(no_ref)} receipt(s) booked without a UPI reference",
          ", ".join(k["name"] for k in no_ref[:10]), [k["key"] for k in no_ref])

    for x in flags:
        note = byk[x["keys"][0]].get("note") if len(x["keys"]) == 1 and x["keys"][0] in byk else ""
        if note and note.startswith("One of "):
            x["detail"] += ". " + note
    flags.sort(key=lambda x: SEV_ORDER[x["severity"]])
    return flags


# ---------------------------------------------------------------------------- BRS

def compute_brs(book_closing: float, bank_closing: float, open_bank: list[dict], open_book: list[dict],
                opening_diff: float = 0.0, holidays=frozenset()) -> dict:
    """Bank Reconciliation Statement, starting from balance as per bank book.

    Balance as per bank book
      + Payments entered in book, not yet debited by bank
      − Receipts entered in book, not yet credited by bank
      + Credits in bank statement, not entered in book
      − Debits in bank statement, not entered in book
      ± Opening difference carried from first reconciliation (not itemised)
      = Balance as per bank statement
    """
    a = round(sum(i["amount"] for i in open_book if i["dir"] == "out"), 2)
    b = round(sum(i["amount"] for i in open_book if i["dir"] == "in"), 2)
    c = round(sum(i["amount"] for i in open_bank if i["dir"] == "in"), 2)
    d = round(sum(i["amount"] for i in open_bank if i["dir"] == "out"), 2)
    hol = [i for i in open_bank if i["dir"] == "in" and i["date"] in holidays]
    computed = round(book_closing + a - b + c - d + opening_diff, 2)
    diff = round(bank_closing - computed, 2)
    return {
        "book_closing": book_closing,
        "add_book_payments_not_debited": a,
        "less_book_receipts_not_credited": b,
        "add_bank_credits_not_in_book": c,
        "c_holiday": round(sum(i["amount"] for i in hol), 2),
        "c_holiday_count": len(hol),
        "less_bank_debits_not_in_book": d,
        "d_charges": round(sum(i["amount"] for i in open_bank if is_agency_charge(i)), 2),
        "d_charges_count": sum(1 for i in open_bank if is_agency_charge(i)),
        "opening_diff": opening_diff,
        "computed_bank_balance": computed,
        "bank_closing": bank_closing,
        "difference": diff,
        "tallies": abs(diff) <= TOL,
        # reconciled without leaning on an unexplained, unitemised difference
        "clean": abs(diff) <= TOL and abs(opening_diff) <= TOL,
        "counts": {
            "a": sum(1 for i in open_book if i["dir"] == "out"),
            "b": sum(1 for i in open_book if i["dir"] == "in"),
            "c": sum(1 for i in open_bank if i["dir"] == "in"),
            "d": sum(1 for i in open_bank if i["dir"] == "out"),
        },
    }
