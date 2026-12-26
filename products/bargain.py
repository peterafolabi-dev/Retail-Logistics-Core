"""Pricing with Madam Risi. A market negotiation made of rules, not an AI model.

The seller opens at the shop price and has a secret lowest price for this buyer. The secret stays on the server, in the
session, so a buyer cannot find it by reading the page. Three promises hold whatever the buyer types:
  1. she never sells below her lowest price,
  2. she never raises a price she has already offered,
  3. a price she says yes to is the price that goes into the cart.
"""
import random
import re

MOST_OFF = 0.16  # the biggest cut the shop allows, before buying more than one
LEAST_OFF = 0.08
PIECES = 5
MAX_TURNS = 14

LINES = {
    "hello": ["Welcome, my customer! That is {ask}. Fine quality. How much will you pay?", "Good to see you! {ask} for this one. Talk to me, how much do you have?", "My customer! Come inside. It is {ask}, but we can talk."],
    "insult": ["{offer}? For this one? Please, let me sell to serious people.", "Ha! {offer} cannot even pay for the nylon bag. Talk better.", "{offer}? Is it the picture you want to buy?", "You want me to close my shop? {offer} is too low."],
    "low": ["{offer} is not close. Bring {ask}.", "I did not buy it for {offer} myself. Take it for {ask}.", "You are trying. Not {offer}. {ask}, and I will wrap it well.", "Add something, my dear. {ask}."],
    "near": ["We are nearly there. {ask}.", "You know how to price! Bring {ask} and carry it.", "Ah, you have done this before. {ask}, let us close it.", "Small thing remaining. {ask}."],
    "same": ["You already said {offer}. I heard you the first time. {ask}.", "{offer} again? The price moves when you move.", "I am still here, and it is still {ask}."],
    "less": ["You are going backwards! You said {best} before.", "Is that how they price in your area? You already offered {best}."],
    "last": ["Last price? For you, {ask}.", "Okay. Because you asked well: {ask}. That is my last."],
    "last_again": ["I told you my last price. {ask}.", "Last is last. {ask}."],
    "high": ["Everybody says it is too much. Then they come back. {ask}.", "It is not too much, it is original. But see, {ask}."],
    "sweet": ["See this one with sweet mouth! Okay, {ask}.", "You will finish me with compliments. {ask}.", "Thank you, my dear. Because of that, {ask}."],
    "sweet_again": ["Sweet words will not pay for my shop. {ask}.", "I like you, but {ask}."],
    "poor": ["Things are hard for everybody. Let me help you small: {ask}.", "I understand. I also have children in school. {ask}."],
    "poor_again": ["We are all managing. {ask}."],
    "walk": ["Wait, wait! Come back. {ask}. Do not let us lose each other.", "Customer! Why are you rushing? Come. {ask}."],
    "walk_again": ["Go well. When you come back it is still {ask}.", "The other shop buys from me. {ask}."],
    "more": ["{n} pieces? Now you are talking. {ask} each.", "You want {n}! Sit down, let me bring you water. {ask} each."],
    "fewer": ["Only {n} now? Then it is {ask} each."],
    "deal": ["Sold! {price}. You price like my own mother.", "Take it. {price}. Do not tell anybody how much you paid.", "Done! {price}. Come back, and bring your friends."],
    "generous": ["You offered more than I asked. I am an honest woman: {price}."],
    "agree": ["Good! {price}. You will enjoy it.", "Sold at {price}. Next time, price me harder."],
    "huh": ["I sell, I do not do long story. {ask}. How much will you pay?", "Tell me a price, my dear. It is {ask} now."],
    "tired": ["We have talked enough. {ask}, take it or leave it.", "My mouth is paining me. {ask} is final."],
    "rude": ["In my own shop? {ask}. No more talk like that.", "Mind your words. {ask}."],
}

WALK = r"\b(bye|leave|leaving|going|go(ing)? (away|elsewhere|to)|another (shop|seller|person)|next (shop|stall)|other shop|walk(ing)? away|forget it|no thanks|never ?mind|not buying)\b"
LAST = r"\b(last|final|best) ?(price|amount|one|offer)?\b|\bhow much last\b"
HIGH = r"\b(too (much|high|cost|costly|expensive)|cost(ly)?|expensive|reduce|bring (it )?down|discount|cheaper)\b|^e? ?too much"
SWEET = r"\b(please|abeg|beautiful|fine|pretty|sweet|mummy|mama|mommy|aunty|auntie|madam|sister|love|nice|god bless|bless you|my customer|good (morning|afternoon|evening|day)|thank)\b"
POOR = r"\b(student|broke|no money|small money|school|salary|sapa|poor|all i have|that'?s all|only have|manage)\b"
YES = r"^(ok(ay)?|yes|yeah|yep|deal|sold|i('?ll| will) (take|pay|buy)( it)?|take it|i agree|agreed|fine|alright|let'?s go|bring it|pack it|wrap it)\W*$"
RUDE = r"\b(thief|useless|stupid|idiot|fool|mad|mumu|nonsense|ole|barawo|fuck|shit)\b"


def step(price):
    """The size of money people really price with."""
    return 100 if price < 5_000 else 500 if price < 60_000 else 1_000 if price < 300_000 else 5_000 if price < 2_000_000 else 10_000


def tidy(value, price, up=False):
    s = step(price)
    return int(-(-value // s) * s) if up else int(value // s * s)


def money(n):
    return f"₦{n:,.0f}"


def read(text, price):
    """What the buyer meant: (intent, amount, pieces)."""
    t = " ".join(str(text or "").lower().replace("₦", " ").replace(",", "").split())[:200]
    pieces = None
    m = re.search(r"\b([1-9]\d?)\s*(pieces?|pcs|pairs?|of (it|them|this)|units?)\b", t) or re.search(r"\b(?:buy(?:ing)?|take|want|for)\s+(two|three|four|five|both)\b", t)
    if m:
        word = m.group(1)
        pieces = int(word) if word.isdigit() else {"two": 2, "both": 2, "three": 3, "four": 4, "five": 5}[word]
        t = t.replace(m.group(0), " ")
    amount, plain = None, []
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(k|m|thousand|million)?\b", t):
        value = float(num) * {"k": 1_000, "thousand": 1_000, "m": 1_000_000, "million": 1_000_000}.get(unit, 1)
        plain.append((value, bool(unit)))
    if plain:
        value, sized = plain[-1]
        if not sized and value < 1_000 <= price * 0.2 and price * 0.1 <= value * 1_000 <= price * 3:
            value *= 1_000  # "forty" for a 45,000 shirt means forty thousand
        amount = value if value > 0 else None
    if re.search(RUDE, t):
        return "rude", None, pieces
    if amount:
        return "offer", amount, pieces
    if pieces:
        return "pieces", None, pieces
    for intent, pattern in (("yes", YES), ("walk", WALK), ("last", LAST), ("poor", POOR), ("high", HIGH), ("sweet", SWEET)):
        if re.search(pattern, t):
            return intent, None, None
    return "huh", None, None


def start(price, seed=None):
    """A new negotiation. price is what the shop shows today, flash sale included."""
    r = random.Random(seed)
    price = int(round(price))
    floor = min(price, max(tidy(price * (1 - r.uniform(LEAST_OFF, MOST_OFF)), price, up=True), 1))
    return {"price": price, "floor": floor, "ask": price, "best": 0, "mood": 60, "turns": 0, "pieces": 1, "used": [], "deal": None, "seed": r.randrange(10**9), "log": []}


def lowest(s):
    """Her lowest price for one piece. Buying more brings it down two percent a piece, up to six."""
    off = 0.02 * min(3, s["pieces"] - 1)
    return max(1, min(s["price"], tidy(s["floor"] * (1 - off), s["price"], up=True)))


def _say(s, kind, **kw):
    options = LINES[kind]
    line = options[(s["seed"] + s["turns"]) % len(options)]
    return line.format(ask=money(s["ask"]), n=s["pieces"], best=money(s["best"]), **{k: money(v) for k, v in kw.items()})


def _drop(s, share):
    """Moves her price down by a share of what is left above her lowest price. Never up, never below."""
    low, before = lowest(s), s["ask"]
    if before <= low:
        return False
    s["ask"] = max(low, min(before - step(s["price"]), tidy(before - (before - low) * share, s["price"])))
    return s["ask"] < before


def answer(s, text, stock=PIECES):
    """One turn. Changes the state and returns {kind, say, face}. Does nothing once there is a deal."""
    if s["deal"]:
        return {"kind": "done", "say": f"We have agreed already: {money(s['deal'])}.", "face": "happy"}
    s["turns"] += 1
    intent, amount, pieces = read(text, s["price"])
    first = intent not in s["used"]
    s["used"].append(intent)
    more = None
    if pieces:
        pieces = max(1, min(pieces, PIECES, max(1, stock)))
        if pieces != s["pieces"]:
            more, s["pieces"] = pieces > s["pieces"], pieces
            if more:
                _drop(s, 0.35)
            else:
                s["ask"] = max(s["ask"], lowest(s))
    low, mood, kind, face = lowest(s), s["mood"], "huh", "calm"

    def close(price, how):
        s["deal"], s["ask"] = int(price), int(price)
        return {"kind": "deal", "say": _say(s, how, price=price), "face": "joy"}

    if intent == "yes":
        return close(s["ask"], "agree")
    if intent == "offer":
        amount = min(int(amount), 10**10)
        if s["pieces"] > 1 and amount > s["price"] * 1.3:
            amount = amount // s["pieces"]  # a price for all of them
        if amount > s["ask"]:
            return close(s["ask"], "generous")
        if amount == s["ask"]:
            return close(amount, "agree")
        gap, moved = s["ask"] - amount, amount - s["best"]
        if amount >= low and (gap <= max(step(s["price"]), s["price"] * 0.012) or (s["turns"] >= 3 and gap <= s["price"] * 0.035) or s["turns"] >= 8):
            return close(amount, "deal")
        if s["best"] and amount < s["best"]:
            kind, face, s["mood"] = "less", "cross", mood - 14
        elif s["best"] and amount == s["best"]:
            kind, face, s["mood"] = "same", "bored", mood - 8
        elif amount < s["price"] * 0.55:
            kind, face, s["mood"] = "insult", "shock" if first else "cross", mood - 16
        else:
            # she comes down when the buyer comes up, and faster when she likes them
            fair = max(0.0, min(1.0, moved / max(1, s["price"] * 0.08))) if s["best"] else 0.6
            _drop(s, (0.16 + 0.24 * fair) * (0.6 + max(0, mood) / 125))
            s["mood"] = min(100, mood + 5)
            kind, face = ("near", "smile") if amount >= s["price"] * 0.82 else ("low", "calm")
        s["best"] = max(s["best"], amount)
        if s["ask"] <= amount:
            return close(amount, "deal")
    elif more is not None:
        kind, face = ("more", "joy") if more else ("fewer", "bored")
        s["mood"] = min(100, mood + 10) if more else mood
    elif intent == "rude":
        kind, face, s["mood"] = "rude", "cross", mood - 30
    elif intent == "walk":
        if first and mood >= 25:
            _drop(s, 0.5)
            kind, face = "walk", "shock"
        else:
            kind, face, s["mood"] = "walk_again", "bored", mood - 10
    elif intent in ("last", "poor", "high", "sweet"):
        share = {"last": 0.4, "poor": 0.22, "high": 0.14, "sweet": 0.2}[intent]
        if first and mood >= 20:
            _drop(s, share)
            kind, face = intent, {"last": "calm", "poor": "smile", "high": "bored", "sweet": "joy"}[intent]
            s["mood"] = min(100, mood + (12 if intent == "sweet" else 0))
        else:
            kind, face = {"high": "high"}.get(intent, f"{intent}_again"), "bored"
            s["mood"] = mood - 5
    if s["turns"] >= MAX_TURNS:
        kind, face = "tired", "bored"
    s["mood"] = max(0, min(100, s["mood"]))
    return {"kind": kind, "say": _say(s, kind, offer=amount or 0), "face": face}


def public(s):
    """What the browser may know. The lowest price is only told after the deal."""
    out = {"price": s["price"], "ask": s["ask"], "pieces": s["pieces"], "mood": s["mood"], "best": s["best"], "deal": s["deal"], "turns": s["turns"], "step": step(s["price"])}
    if s["deal"]:
        saved, could = s["price"] - s["deal"], s["price"] - lowest(s)
        out.update(saved=saved * s["pieces"], lowest=lowest(s), score=round(100 * saved / could) if could else 100)
    return out
