"""The shopping assistant: understands the message, searches the live shop, asks the model, checks the answer."""
import difflib
import logging
import re
import time

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from . import prompts
from .models import Product
from .shop_facts import COMMON_QUESTIONS, facts_text

logger = logging.getLogger(__name__)

MAX_MESSAGE = 1500
MAX_HISTORY = 12          # messages remembered from this chat
HISTORY_CHARS = 1200      # of each one
MAX_PRODUCTS = 8          # products given with their full details
MAX_INDEX = 220           # a shop up to this size is shown to the model whole, name and price
MAX_CARDS = 4
MODEL_TIMEOUT = 20
DEFAULT_MODEL = 'openai/gpt-oss-120b'
RATE_KEY, RATE_MAX, RATE_WINDOW = 'assistant_times', 15, 60

LINK = re.compile(r'\[([^\]\n]+)\]\(\s*(?:https?://[^/\s)]+)?/products/(product|price)/(\d+)/?\s*\)')
MONEY = re.compile(r'₦\s?([\d,]+(?:\.\d+)?)')


# ---------- the shop ----------

def catalog():
    """Every product that can be bought now, as light dicts."""
    items = cache.get('assistant_catalog')
    if items is None:
        items = []
        for p in Product.objects.all().order_by('category', 'name'):
            if p.is_out_of_stock:
                continue
            sale = p.has_active_sale
            items.append({
                'id': p.id, 'name': p.name, 'category': p.get_category_display(), 'price': float(p.sale_price if sale else p.price),
                'was': float(p.price) if sale else None, 'left': p.available_stock, 'about': _short(p.description), 'image': p.image_src,
                'words': _words(p.name), 'cat_words': _words(f'{p.category} {p.get_category_display()}'), 'more': _words(p.description or '')})
        cache.set('assistant_catalog', items, 120)
    return items


def _short(text, limit=420):
    """The useful part of a description on one line."""
    text = re.sub(r'\s+', ' ', re.sub(r'\bHighlights\b', '', text or '').replace('•', ';')).strip(' ;')
    return text if len(text) <= limit else text[:limit].rsplit(' ', 1)[0] + '...'


def money(n):
    return f'₦{n:,.0f}'


def _line(p):
    bits = [f"{p['id']} | {p['name']} | {p['category']} | {money(p['price'])}"]
    if p['was']:
        bits.append(f"on sale, normal price {money(p['was'])}")
    if p['left'] is not None and p['left'] <= 5:
        bits.append(f"only {p['left']} left")
    if p['about']:
        bits.append(p['about'])
    return ' | '.join(bits)


def _shelf(items):
    """The whole shop in a few lines: number, name and price, cheapest first. Only the size of each part when the shop is big."""
    groups = {}
    for p in items:
        groups.setdefault(p['category'], []).append(p)
    out = []
    for name, ps in sorted(groups.items()):
        ps.sort(key=lambda p: p['price'])
        if len(items) <= MAX_INDEX:
            out.append(f'{name}: ' + '; '.join(f"{p['id']} {p['name']} {money(p['price'])}" for p in ps))
        else:
            out.append(f"{name}: {len(ps)} items, {money(ps[0]['price'])} to {money(ps[-1]['price'])}")
    return '\n'.join(out)


# ---------- search ----------

STOP = set("""a about all also am an and any anything are as at be been best better buy but by can cheap cheaper cheapest could customer do does
dont expensive find for from get give good got great had has have hello help her hey hi him his how i if in is it its item items just kind know like
looking me more most much my need new nice no not now of ok on one only or other our please premium price prices product products recommend sell she he
show so some something stuff than thank thanks that the their them then there these they thing things think this those to too top under up us use
very want was we what whats when where which who why will with would you your yours budget within below above over between less naira around abeg dey
wetin which person people someone also really first second third two three ones compare difference versus vs works work available stock gift present birthday girlfriend boyfriend wife husband mum
mother mom dad father sister brother friend son daughter baby child kid boss school travel travelling traveling long take taking mean means delivery deliver
return returns refund pay payment order wat wot d dis dat u ur pls plz big small color size last before after again maybe option different same cost""".split())
SAME = {'phone': 'phones smartphone', 'mobile': 'phones', 'handset': 'phones', 'laptop': 'laptops', 'computer': 'laptops', 'pc': 'laptops gaming',
        'macbook': 'laptops', 'tv': 'television tv', 'fridge': 'refrigerator fridge', 'freezer': 'refrigerator freezer', 'shoe': 'sneakers shoes', 'shoes': 'sneakers',
        'trainers': 'sneakers', 'canvas': 'sneakers', 'kicks': 'sneakers', 'earpiece': 'earbuds headphones airpods', 'earphone': 'earbuds headphones airpods', 'earphones': 'earbuds headphones airpods',
        'headset': 'headphones headset', 'wristwatch': 'watches watch', 'watch': 'watches', 'clothes': 'fashion', 'cloth': 'fashion', 'wear': 'fashion', 'dress': 'fashion dress',
        'gym': 'fitness', 'exercise': 'fitness', 'workout': 'fitness', 'game': 'gaming', 'games': 'gaming', 'console': 'gaming console playstation xbox', 'ps5': 'playstation gaming',
        'kitchen': 'kitchen appliances', 'cook': 'kitchen appliances cooker', 'cream': 'serum skin', 'skincare': 'serum skin', 'makeup': 'filter makeup', 'speaker': 'speaker sound', 'bag': 'bag backpack',
        'charger': 'charger power', 'powerbank': 'power bank'}


def _stem(w):
    return w[:-1] if len(w) > 3 and w.endswith('s') and not w.endswith('ss') else w


def _words(text):
    return {_stem(w) for w in re.findall(r'[a-z0-9]+', (text or '').lower()) if len(w) > 1}


def _query(text, known=()):
    found = set()
    for w in re.findall(r'[a-z0-9]+', text.lower()):
        if w in STOP or len(w) < 2 or re.fullmatch(r'\d+(k|m)?', w):
            continue
        if known and len(w) > 3 and _stem(w) not in known and w not in SAME and _stem(w) not in SAME:  # a spelling mistake, or blend for blender
            near = [k for k in known if k.startswith(_stem(w)) and len(k) - len(w) < 4] or difflib.get_close_matches(_stem(w), [*known, *SAME], 1, .8)
            w = near[0] if near else w
        found.add(_stem(w))
        for extra in SAME.get(w, SAME.get(_stem(w), '')).split():
            found.add(_stem(extra))
    return found


def budget(text):
    """(lowest, highest) price in the message, None where there is none."""
    t = text.lower().replace('₦', ' ').replace(',', '')
    n = r'(\d+(?:\.\d+)?)\s*(k|m|thousand|million|hundred thousand)?\b'

    def val(num, unit):
        return float(num) * {'k': 1e3, 'thousand': 1e3, 'hundred thousand': 1e5, 'm': 1e6, 'million': 1e6}.get(unit or '', 1)
    m = re.search(rf'(?:between|from)?\s*{n}\s*(?:and|to|-)\s*{n}', t)
    if m:
        a, b = val(m[1], m[2] or m[4]), val(m[3], m[4])
        if min(a, b) >= 1000:
            return min(a, b), max(a, b)
    m = re.search(rf'(?:under|below|less than|within|max(?:imum)?|up to|not more than|budget(?: is| of)?|have|only|about|around)\s*(?:n|ngn|naira)?\s*{n}', t)
    if m and val(m[1], m[2]) >= 1000:
        v = val(m[1], m[2])
        return None, v * (1.1 if re.search(r'about|around', m[0]) else 1)
    m = re.search(rf'(?:above|over|more than|from|at least)\s*{n}', t)
    if m and val(m[1], m[2]) >= 1000:
        return val(m[1], m[2]), None
    m = re.search(r'\b(\d+(?:\.\d+)?)\s*(k|m|million|thousand)\b', t)
    if m:
        return None, val(m[1], m[2])
    m = re.search(r'(?<![\w.])(\d{4,9})(?![\w.])', t)  # a bare 200000
    return (None, float(m[1])) if m and float(m[1]) >= 5000 else (None, None)


def _score(p, words):
    return sum(5 * (w in p['words']) + 4 * (w in p['cat_words']) + (w in p['more']) for w in words)


def search(message, history=(), items=None):
    """The products this message is most likely about, with a note on the budget. Their full details go to the model."""
    items = catalog() if items is None else items
    known = set().union(*[p['words'] | p['cat_words'] | p['more'] for p in items]) if items else set()
    lower = message.lower()
    before = ' '.join(h['content'] for h in list(history)[-4:] if h['role'] == 'user')
    words, old, (low, high) = _query(message, known), _query(before, known), budget(message)
    follow = not words or len(words) <= 2 and bool(re.search(
        r'\b(it|that|this|those|them|they|ones?|cheaper|first|second|third|other|another|more|both|two)\b', lower))
    if (low, high) == (None, None) and follow:
        low, high = budget(before)
    talked = []  # products linked in the last answers stay in view, so "the second one" works
    for h in reversed(list(history)[-4:]):
        if h['role'] == 'assistant':
            talked += [int(m[3]) for m in LINK.finditer(h['content'])]
    talked = list(dict.fromkeys(talked))

    def fits(p):
        return (low is None or p['price'] >= low) and (high is None or p['price'] <= high)
    scored = [(s, p) for p in items if (s := _score(p, words) * 2 + (_score(p, old) if follow else 0))]
    # "my mum is turning 60, budget 50k" names no product, so a chance word in a description must not decide
    only_budget = high is not None and not any((words | (old if follow else set())) & (p['words'] | p['cat_words']) for p in items)
    if only_budget:
        scored = []
    top = max((s for s, _ in scored), default=0)
    scored = [x for x in scored if x[0] >= top * .5]
    how, found = '', [x for x in scored if fits(x[1])]
    if scored and not found:  # the right thing, but not at that price
        found = sorted(scored, key=lambda x: x[1]['price'], reverse=high is None)
        how = f' (none of these fit the budget of {money(high)}; the cheapest is first)' if high is not None else f' (nothing costs {money(low)} or more)'
    elif re.search(r'cheap|afford|lowest', lower):
        found.sort(key=lambda x: x[1]['price'])
    elif re.search(r'\b(best|premium|top|high.?end|flagship|expensive)\b', lower):
        found.sort(key=lambda x: (-x[0], -x[1]['price']))
    else:
        found.sort(key=lambda x: (-x[0], x[1]['price']))
    found = [p for _, p in found]
    if only_budget:  # only a budget, like a gift: the best of each part of the shop
        groups = {}
        for p in sorted(filter(fits, items), key=lambda p: -p['price']):
            groups.setdefault(p['category'], p)
        found = list(groups.values())
    by_id = {p['id']: p for p in items}
    kept = [by_id[i] for i in talked if i in by_id and not (only_budget and not fits(by_id[i]))][:5]
    return (kept + [p for p in found if p['id'] not in talked])[:MAX_PRODUCTS], how


# ---------- the answer ----------

def tidy(text, items):
    """Makes the model's words safe to show: clean marks, real links, and prices that match the shop."""
    by_id = {p['id']: p for p in items}
    text = re.sub(r'[\u00a0\u2007\u2009\u202f]', ' ', str(text or '')).replace('\r\n', '\n').replace('\u2011', '-')
    text = re.sub(r'<br\s*/?>', ' ', text)
    text = re.sub(r'(?<=\d)\s*[\u2013\u2014]\s*(?=[₦\d])', ' to ', text)
    text = re.sub(r'\s+[\u2014\u2013]\s+', ', ', text).replace('\u2014', ', ')
    out = []
    for line in text.split('\n'):
        line = re.sub(r'^(\s*)[*•·▪●]\s+', r'\1- ', line.rstrip())
        if line.count('**') % 2:
            line = line.replace('**', '')
        line = re.sub(r'(?<![*\w])\*(?![*\s])([^*\n]+?)(?<!\s)\*(?![*\w])', r'\1', line)
        line = re.sub(r'(?<!\*)\*(?!\*)', '', line)

        def link(m):
            return f'[{m[1].replace("**", "")}](/products/{m[2]}/{m[3]}/)' if int(m[3]) in by_id else m[1]
        line = LINK.sub(link, line)
        line = re.sub(r'\*\*(\[[^\]]+\]\([^)]+\))\*\*', r'\1', line)
        # the price written right after a product link must be that product's price
        pieces, last = [], 0
        for m in LINK.finditer(line):
            if m[2] != 'product':
                continue
            after = re.compile(r'(\s*(?:[,:(|-]|for|at|is|costs|now)*\s*(?:\*\*)?)₦\s?\d+(?:,\d{3})*(?:\.\d+)?').match(line, m.end())
            if after:
                pieces.append(line[last:m.end()] + after[1] + money(by_id[int(m[3])]['price']))
                last = after.end()
        out.append(''.join(pieces) + line[last:])
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(out)).strip()


def cards(text, items):
    by_id, seen = {p['id']: p for p in items}, []
    for m in LINK.finditer(text):
        if m[2] == 'product' and int(m[3]) in by_id and int(m[3]) not in seen:
            seen.append(int(m[3]))
    return [{'name': by_id[i]['name'], 'price': money(by_id[i]['price']), 'was': money(by_id[i]['was']) if by_id[i]['was'] else '',
             'image': by_id[i]['image'], 'url': f'/products/product/{i}/'} for i in seen[:MAX_CARDS]]


MAX_WAIT = 6  # seconds a customer may wait for a busy model


def _models():
    """Each Groq model has its own free limit, so the next one is tried when one is full."""
    first = getattr(settings, 'GROQ_MODEL', '') or DEFAULT_MODEL
    spare = [m.strip() for m in getattr(settings, 'GROQ_FALLBACK_MODELS', '').split(',')]
    return [first] + [m for m in spare if m and m != first]


BIG, QUICK = 'openai/gpt-oss-120b', 'openai/gpt-oss-20b'
HARD = re.compile(r'\b(compare|comparison|versus|vs|differen\w*|better|best|recommend|suggest|advi[sc]e|which|why|explain|worth|gift|birthday|should i|'
                  r'calculate|solve|essay|write)\b', re.I)
REFUSED = re.compile(r"^\W*(i[’']?m\s+)?(very\s+)?sorry,?\s+(but\s+)?i\s+can(no|[’'])t\s+(help|assist|comply)[^.\n]{0,40}\.?\s*$", re.I)
_resting = {}  # model -> time it is free again


def _pick(message):
    """The free plan gives the big model only about 100 questions a day, shared with StudyFlow. Questions that need
    judgement get it first, simple ones start with the quick model, and a model that said it is full is skipped."""
    models = _models()
    if BIG in models and QUICK in models and not HARD.search(message):
        models.remove(BIG)
        models.insert(models.index(QUICK) + 1, BIG)
    now = time.monotonic()
    return [m for m in models if _resting.get(m, 0) <= now] or models


def ask_model(messages, max_tokens=1100):
    """The first model that answers well. If all are busy but one is free again in a moment, wait and ask once more."""
    waits = []
    text = _ask_each(messages, max_tokens, waits)
    if text is None and waits and min(waits) <= MAX_WAIT:
        time.sleep(min(waits) + .2)
        text = _ask_each(messages, max_tokens, [])
    return text


def _ask_each(messages, max_tokens, waits):
    from .utils import _get_groq_api_key
    key = _get_groq_api_key()
    if not key:
        logger.error('GROQ_API_KEY is not configured.')
        return None
    for model in _pick(messages[-1]['content'] if messages else ''):
        body = {'model': model, 'messages': messages, 'temperature': 0.4, 'max_tokens': max_tokens}
        if 'gpt-oss' in model:  # it thinks before it writes, and the thinking counts as tokens
            body.update(reasoning_effort='low', include_reasoning=False)
        elif model.startswith('qwen/'):
            body['reasoning_effort'] = 'none'  # keep its thinking out of the answer
        try:
            r = requests.post('https://api.groq.com/openai/v1/chat/completions', json=body, timeout=MODEL_TIMEOUT,
                              headers={'Authorization': f'Bearer {key}', 'User-Agent': 'RedCart/1.0'})
            if r.status_code == 429:
                try:
                    wait = float(r.headers.get('retry-after'))
                    waits.append(wait)
                    if wait > MAX_WAIT:
                        _resting[model] = time.monotonic() + wait
                except (TypeError, ValueError):
                    pass
            r.raise_for_status()
            choice = r.json()['choices'][0]
            text = (choice['message'].get('content') or '').strip()
            if choice.get('finish_reason') == 'length' and text:  # cut off: end at the last full sentence or line
                text = re.sub(r'(?s)(.*[.!?)\n]).*', r'\1', text).strip()
            if text and not REFUSED.match(text):  # a cold one-line refusal: another model may see the question is fine
                return text
            logger.warning('Assistant model %s sent no useful answer; trying the next one', model)
        except (requests.exceptions.RequestException, KeyError, IndexError, TypeError, ValueError) as exc:
            logger.warning('Assistant model %s failed (%s); trying the next one', model, str(exc).replace(key, '[hidden]')[:200])
    return None


HELLO = re.compile(r"^\s*(hi+|hello+|hey+|yo|sup|good\s*(morning|afternoon|evening|day)|how\s*far|how\s*are\s*you|what'?s\s*up)[\s!.?,]*(redcart|there|please)?[\s!.?]*$", re.I)
THANKS = re.compile(r"^\s*(thanks?|thank\s*you|thx|ok(ay)?|cool|nice|great|perfect|alright|bye|goodbye)[\s!.,]*(so\s*much|very\s*much|a\s*lot|thanks?|thank\s*you|bye)?[\s!.]*$", re.I)
HUMAN = re.compile(r'\b((speak|talk|chat)\s*(to|with)\s*(a\s*|an\s*|your\s*)?(human|person|agent|someone|staff|manager|support)|real\s*(person|human)|human\s*(support|agent)|customer\s*care|make\s*a\s*complaint)\b', re.I)
ORDER = re.compile(r"\b(where('?s|\s*is)\s*my\s*(order|package|parcel|item)|track(ing)?\s*(my\s*)?(order|package|parcel)|(check|see|show|view)\s*(me\s*)?my\s*orders?|my\s*orders\b|(my\s*)?order\s*status|status\s*of\s*(my\s*)?order|order\s*(number|no\.?|#)\s*#?\d+|order\s+\d{2,}\s*[?.!]*$)", re.I)


def _slow_down(session):
    if session is None:
        return False
    now = time.time()
    times = [t for t in session.get(RATE_KEY, []) if now - t < RATE_WINDOW]
    if len(times) >= RATE_MAX:
        return True
    session[RATE_KEY] = times + [now]
    return False


def order_answer(message, user):
    """Order news comes straight from the database, never from the model, and only for this customer's own orders."""
    from .models import Order
    if user is None or not getattr(user, 'is_authenticated', False):
        return 'Please [sign in](/products/login/) first, so I can see your orders. Then ask me again.'
    found = re.search(r'(?:order\s*(?:number|no\.?|#)?\s*#?\s*|#)(\d{1,10})', message, re.I)
    if found:
        order = Order.objects.filter(user=user, id=int(found[1])).first()
        if not order:
            return f"I can't find order {found[1]} on your account. Check the number in your email, or ask me to show your orders."
        parts = [f'Order **{order.id}** is **{order.get_status_display().lower()}**.']
        if order.delivered_date:
            parts.append(f'It was delivered on {order.delivered_date:%-d %B %Y}.')
        elif order.shipped_date:
            parts.append(f'It was sent on {order.shipped_date:%-d %B %Y}.')
        if order.tracking_number:
            parts.append(f'The tracking number is {order.tracking_number}.')
        parts.append(f'The total is {money(order.total)}, and the payment is {order.get_payment_status_display().lower()}.')
        return ' '.join(parts) + f'\n\n[See every step](/products/orders/{order.id}/track/)'
    orders = list(Order.objects.filter(user=user).order_by('-created_at')[:5])
    if not orders:
        return "You don't have any orders yet."
    return 'Here are your latest orders:\n\n' + '\n'.join(
        f'- [Order {o.id}](/products/orders/{o.id}/track/): {o.get_status_display().lower()}, {money(o.total)}' for o in orders)


RULES = ((r'return|refund|exchange|money back|do(es)?n.?t like', 'Can I return something?'), (r'bargain|discount|reduce|last price', 'How does bargaining work?'),
         (r'deliver|shipping|how long|arrive', 'How much is delivery?'), (r'\bpay|cash|transfer|ussd|card', 'How can I pay?'), (r'\b(otp|pin|scam)\b', 'Will RedCart ever ask for my PIN or OTP?'))


def known_answer(message):
    """The shop's own written answer, for when no model can reply."""
    for pattern, question in RULES:
        if re.search(pattern, message, re.I):
            return dict(COMMON_QUESTIONS)[question]


def reply(message, history=(), session=None, user=None):
    """One answer: {'text': markdown, 'products': cards for the products it names}."""
    message = str(message or '').strip()[:MAX_MESSAGE]

    def plain(text):
        return {'text': text, 'products': []}
    if _slow_down(session):
        return plain(prompts.TOO_FAST)
    name = (getattr(user, 'first_name', '') or '').strip().split(' ')[0] if user is not None else ''
    if HELLO.match(message) and not history:
        return plain(prompts.HELLO.format(name=f' {name}' if name else ''))
    if THANKS.match(message):
        return plain(prompts.THANKS)
    if HUMAN.search(message):
        return plain(prompts.HUMAN)
    if ORDER.search(message):
        return plain(order_answer(message, user))

    items = catalog()
    if not items:
        return plain(prompts.EMPTY_SHOP)
    past = [{'role': h['role'], 'content': str(h['content'])[:HISTORY_CHARS]} for h in list(history)[-MAX_HISTORY:]
            if h.get('role') in ('user', 'assistant') and str(h.get('content', '')).strip()]
    found, how = search(message, past, items)
    system = prompts.system_prompt(
        facts=facts_text(), shelf=_shelf(items), products='\n'.join(_line(p) for p in found), searched=how,
        customer=f'Their first name is {name}.' if name else '', today=f'{timezone.localdate():%A %-d %B %Y}')
    raw = ask_model([{'role': 'system', 'content': system}] + past + [{'role': 'user', 'content': message}])
    if not raw:
        rule = known_answer(message)
        if rule:
            return plain(rule)
        low, high = budget(message)
        found = [p for p in found if (high is None or p['price'] <= high) and (low is None or p['price'] >= low)]
        if not found:
            return plain(prompts.OFFLINE)
        text = prompts.OFFLINE_WITH_PRODUCTS.format(items='\n'.join(f"- [{p['name']}](/products/product/{p['id']}/), {money(p['price'])}" for p in found[:4]))
    else:
        text = tidy(raw, items)
    return {'text': text, 'products': cards(text, items)}
