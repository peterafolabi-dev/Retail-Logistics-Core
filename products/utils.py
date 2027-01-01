"""
Utility functions for RedCart e-commerce
"""
import hashlib
import json
import os
import re
import requests
from urllib.parse import quote
import time
from functools import wraps

from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.conf import settings
from django.utils.html import strip_tags
from .models import EmailLog, EmailTemplate, Product
from . import prompts
from . import rag
import logging

logger = logging.getLogger(__name__)

# Simple in-memory cache for AI responses
_AI_RESPONSE_CACHE = {}
_CATALOG_CACHE = None
_CATALOG_CACHE_TIME = 0
CATALOG_CACHE_TTL = 300  # 5 minutes


# ============ EMAIL UTILITIES ============

def email_is_configured():
    """True when the active email backend has the credentials it needs to deliver mail."""
    backend = getattr(settings, 'EMAIL_BACKEND', '')
    if backend.startswith('anymail.backends.brevo'):
        return bool(getattr(settings, 'BREVO_API_KEY', ''))
    if backend.endswith('smtp.EmailBackend'):
        return bool(getattr(settings, 'EMAIL_HOST_USER', '') and getattr(settings, 'EMAIL_HOST_PASSWORD', ''))
    return True  # console / locmem / file backends used in development and tests


DEFAULT_EMAIL_SUBJECTS = {
    'order_confirmation': 'Your RedCart order is confirmed',
    'order_shipped': 'Your RedCart order is on its way',
    'order_delivered': 'Your RedCart order has been delivered',
    'welcome': 'Welcome to RedCart',
    'contact_reply': 'Reply from RedCart support',
    'newsletter': "You're subscribed to RedCart",
}


def _email_context(context):
    context.setdefault('site_name', 'RedCart')
    # Links in emails must point at our real domain, never a placeholder.
    context.setdefault('site_url', (getattr(settings, 'SITE_URL', '') or '').rstrip('/'))
    context.setdefault('support_email', getattr(settings, 'SUPPORT_EMAIL', ''))
    return context


def _plain_text(html_message):
    """Readable plain-text alternative: strip tags and collapse the blank lines tables leave behind."""
    text = strip_tags(html_message)
    lines = [line.strip() for line in text.splitlines()]
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


def _subject_for(email_type, context):
    """Admin-editable subject from EmailTemplate when present, else a sensible default."""
    template = EmailTemplate.objects.filter(email_type=email_type, is_active=True).first()
    subject = template.subject if template else DEFAULT_EMAIL_SUBJECTS.get(email_type, 'A message from RedCart')
    order = context.get('order')
    if order is not None and getattr(order, 'id', None) and '#' not in subject:
        subject = f'{subject} (#{order.id})'
    return subject


def send_email(user, email_type, context=None, recipient_email=None):
    """
    Render emails/<email_type>.html and send it.

    Args:
        user: User object (may be None when recipient_email is given)
        email_type: Template name, e.g. 'order_confirmation'
        context: Dictionary with template context
        recipient_email: Override recipient email (default: user.email)
    """
    context = _email_context(context or {})
    recipient = recipient_email or (user.email if user else '')
    subject = ''
    try:
        if not recipient:
            logger.warning('Skipping %s email: no recipient address.', email_type)
            return False
        context['user'] = user
        subject = _subject_for(email_type, context)
        html_message = render_to_string(f'emails/{email_type}.html', context)

        send_mail(
            subject=subject,
            message=_plain_text(html_message),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[recipient],
            html_message=html_message,
            fail_silently=False,
        )
        if user is not None:
            EmailLog.objects.create(user=user, email_type=email_type, recipient=recipient, subject=subject, status='sent')
        logger.info('Email sent: %s to %s', email_type, recipient)
        return True
    except Exception:
        logger.exception('Error sending %s email to %s', email_type, recipient)
        if user is not None:
            EmailLog.objects.create(user=user, email_type=email_type, recipient=recipient, subject=subject, status='failed')
        return False


def send_newsletter_confirmation_email(email):
    """Send the branded "you're subscribed" email. Raises on delivery failure so the view can report it."""
    context = _email_context({
        'email': email,
        'unsubscribe_url': f"{(settings.SITE_URL or '').rstrip('/')}/products/newsletter/unsubscribe/?email={quote(email)}",
    })
    html_message = render_to_string('emails/newsletter.html', context)
    send_mail(
        subject=_subject_for('newsletter', context),
        message=_plain_text(html_message),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[email],
        html_message=html_message,
        fail_silently=False,
    )
    logger.info('Newsletter confirmation email sent to %s', email)
    return True


def send_order_confirmation_email(order):
    """Send order confirmation email"""
    context = {
        'order': order,
        'items': order.items.all(),
        'total': order.total,
    }
    return send_email(order.user, 'order_confirmation', context)


def send_order_shipped_email(order):
    """Send order shipped notification"""
    context = {
        'order': order,
        'tracking_number': order.tracking_number,
    }
    return send_email(order.user, 'order_shipped', context)


def send_order_delivered_email(order):
    """Send order delivered notification"""
    context = {'order': order}
    return send_email(order.user, 'order_delivered', context)


def send_welcome_email(user):
    """Send welcome email to new user"""
    context = {'username': user.username}
    return send_email(user, 'welcome', context)


def send_contact_reply_email(contact_submission, reply_message):
    """Send reply to contact form submission"""
    context = {
        'name': contact_submission.name,
        'subject': contact_submission.subject,
        'reply': reply_message,
    }
    return send_email(
        user=None,
        email_type='contact_reply',
        context=context,
        recipient_email=contact_submission.email
    )


# ============ INVENTORY UTILITIES ============

def update_stock(product, quantity, reason='adjustment'):
    """
    Update product stock with tracking

    Args:
        product: Product instance
        quantity: Amount to change (positive or negative)
        reason: Reason for change ('sale', 'return', 'restock', 'adjustment')
    """
    from .models import InventoryLog

    if product.stock_quantity is not None:
        product.stock_quantity += quantity
    else:
        product.stock += quantity

    product.save()

    InventoryLog.objects.create(
        product=product,
        quantity_changed=quantity,
        reason=reason
    )

    logger.info(f"Stock updated for {product.name}: {quantity} ({reason})")

    if product.available_stock < 5:
        logger.warning(f"Low stock alert for {product.name}: {product.available_stock} remaining")

    return product


def check_stock_availability(product, quantity, variant=None):
    """Check if sufficient stock is available"""
    if variant:
        return variant.stock >= quantity
    return product.stock >= quantity


# ============ ORDER UTILITIES ============

def generate_tracking_number(order_id):
    """Generate a tracking number for an order"""
    import uuid
    return f"RC-{order_id}-{str(uuid.uuid4())[:8].upper()}"


def calculate_tax(subtotal, tax_rate=0.075):
    """Calculate tax on order (7.5% for Nigeria)"""
    return round(subtotal * tax_rate, 2)


def apply_discount_code(code, subtotal):
    """
    Apply discount code and return discount amount

    Returns:
        (discount_amount, error_message) tuple
    """
    from .models import DiscountCode

    try:
        discount = DiscountCode.objects.get(code__iexact=code)

        if not discount.is_valid:
            return 0, "This discount code is no longer valid"

        if subtotal < discount.min_purchase:
            return 0, f"Minimum purchase of ₦{discount.min_purchase:,.2f} required"

        if discount.discount_type == 'percentage':
            discount_amount = subtotal * (discount.discount_value / 100)
        else:
            discount_amount = discount.discount_value

        discount_amount = min(discount_amount, subtotal)

        return discount_amount, None

    except DiscountCode.DoesNotExist:
        return 0, "Invalid discount code"


# ============ RECOMMENDATION UTILITIES ============

def get_product_recommendations(product, limit=4):
    """Get recommended products for a given product"""
    from .models import ProductRecommendation

    try:
        recommendation = ProductRecommendation.objects.get(product=product)
        return recommendation.frequently_bought_with.all()[:limit]
    except ProductRecommendation.DoesNotExist:
        return Product.objects.filter(
            category=product.category
        ).exclude(id=product.id)[:limit]


# ============ AI UTILITIES (Groq) ============

def _get_cached_catalog():
    """
    Get all in-stock products with caching to reduce database queries.
    Returns a list of dicts: {'display': str, 'search_text': str}
      - 'display' is the short line shown to the model/customer (name/category/price)
      - 'search_text' includes the description too, used only for retrieval matching
    Out-of-stock items are excluded so the bot never recommends something
    that can't actually be bought.
    """
    global _CATALOG_CACHE, _CATALOG_CACHE_TIME
    current_time = time.time()

    if _CATALOG_CACHE is not None and (current_time - _CATALOG_CACHE_TIME) < CATALOG_CACHE_TTL:
        return _CATALOG_CACHE

    products = Product.objects.all().values(
        'id', 'name', 'price', 'category', 'description', 'stock_quantity', 'stock'
    ).order_by('category', 'name')

    catalog = []
    for p in products:
        # Some products use stock_quantity, some use stock — mirrors update_stock()'s logic.
        # If neither field is populated, we don't hide the item (assume stock isn't tracked for it).
        effective_stock = p.get('stock_quantity')
        if effective_stock is None:
            effective_stock = p.get('stock')
        if effective_stock is not None and effective_stock <= 0:
            continue  # out of stock — skip

        display = f"{p['name']} (Category: {p['category']}) — ₦{p['price']:,.0f}"
        description = (p.get('description') or '')[:200]
        search_text = f"{p['name']} {p['category']} {description}"
        catalog.append({'display': display, 'search_text': search_text})

    _CATALOG_CACHE = catalog
    _CATALOG_CACHE_TIME = current_time
    return catalog


def _get_groq_api_key():
    """Return the configured Groq API key from Django settings or environment."""
    api_key = (
        getattr(settings, 'GROQ_API_KEY', '')
        or os.environ.get('GROQ_API_KEY', '')
        or getattr(settings, 'GROK_API_KEY', '')
        or os.environ.get('GROK_API_KEY', '')
    )
    return (api_key or '').strip()


def _call_groq(prompt=None, messages=None, max_tokens=250, retries=2, timeout=30):
    """
    Send a prompt to the Groq OpenAI-compatible endpoint.

    Accepts either:
      - prompt: a single string (wrapped as one user message), or
      - messages: a full messages list (e.g. [{'role': 'system', ...}, {'role': 'user', ...}, ...])
    """
    selected_model = settings.GROQ_MODEL
    if not selected_model:
        logger.error('GROQ_MODEL env var is not set')
        return None

    api_key = _get_groq_api_key()
    if not api_key:
        logger.error('GROQ_API_KEY is not configured.')
        return None

    if messages is None:
        if prompt is None:
            raise ValueError('_call_groq requires either "prompt" or "messages".')
        messages = [{'role': 'user', 'content': prompt}]

    # The free Groq tier allows only a few requests a minute and a day per model. When one model
    # is full (429), try the next, which has its own limit.
    fallbacks = [m.strip() for m in getattr(settings, 'GROQ_FALLBACK_MODELS', '').split(',')]
    models = [selected_model] + [m for m in fallbacks if m and m != selected_model]

    for model in models:
        try:
            payload = {
                'model': model,
                'max_tokens': max_tokens,
                'messages': messages,
                'temperature': 0.65,
            }
            if model.startswith('qwen/'):
                payload['reasoning_effort'] = 'none'  # keep the model's thinking out of the reply

            headers = {
                'Content-Type': 'application/json',
                'Authorization': f'Bearer {api_key}',
                'User-Agent': 'Mozilla/5.0',
            }

            response = requests.post(
                'https://api.groq.com/openai/v1/chat/completions',
                json=payload,
                headers=headers,
                timeout=10,
            )
            response.raise_for_status()
            data = response.json()
            choice = data['choices'][0]
            content = choice['message']['content']
            finish_reason = choice.get('finish_reason')
            if finish_reason == 'length':
                logger.warning(
                    'Groq response was truncated by max_tokens (finish_reason=length). '
                    'Consider raising max_tokens for this call.'
                )
            if isinstance(content, list):
                content = ''.join(part.get('text', '') for part in content if isinstance(part, dict))
            return str(content).strip()
        except requests.exceptions.Timeout:
            logger.error('Groq API request timed out after 10 seconds.')
            return None
        except requests.exceptions.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 'unknown'
            body = exc.response.text if exc.response is not None else str(exc)
            body = body.replace(api_key, '[REDACTED]')
            if status == 429 and model != models[-1]:
                logger.warning('Groq rate limit on %s; trying the next model', model)
                continue
            logger.error('Groq API HTTP error (%s): %s', status, body)
            return None
        except requests.exceptions.RequestException as exc:
            error_message = str(exc).replace(api_key, '[REDACTED]')
            logger.error('Groq API request failed: %s', error_message)
            return None
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            logger.error('Unexpected Groq API response structure: %s', exc)
            return None
        except Exception as exc:
            error_message = str(exc).replace(api_key, '[REDACTED]')
            logger.error('Groq API request failed: %s', error_message)
            return None

    return None


def _looks_incomplete(text, min_length=15):
    """
    Heuristic check for a response that got cut off or came back malformed
    (e.g. Groq returning a fragment like "I'm" instead of a full reply).
    Not perfect, but catches the obvious cases so we never cache — or
    silently serve — a broken response twice.
    """
    if not text:
        return True
    stripped = text.strip()
    if len(stripped) < min_length:
        return True
    # Ends mid-word/mid-thought: no terminal punctuation and doesn't end
    # with a normal closing character.
    if stripped[-1] not in '.!?"\'):':
        return True
    return False


def _parse_ai_items(text, limit=4):
    """Parse a plain-text AI response into a list of product names."""
    if not text:
        return []

    candidates = []
    for part in re.split(r'[\r\n;]+', text):
        line = part.strip()
        if not line:
            continue
        line = re.sub(r'^[\d\s\-\.\)]+', '', line).strip()
        if line:
            candidates.append(line)
        if len(candidates) >= limit:
            break
    return candidates


def get_product_recommendations_ai(product, limit=4):
    """Ask Groq AI for smart product recommendations using catalog data."""
    try:
        candidates = list(Product.objects.filter(category=product.category).exclude(id=product.id)[:20])
        if not candidates:
            return get_product_recommendations(product, limit)

        candidate_lines = [
            f"{c.name} — ₦{c.price:,.2f} — {c.description[:80].strip()}"
            for c in candidates
        ]

        prompt = (
            f"You are a helpful shopping assistant for RedCart. The customer is viewing:\n"
            f"Name: {product.name}\n"
            f"Category: {product.category}\n"
            f"Price: ₦{product.price:,.2f}\n"
            f"Description: {product.description.strip()}\n\n"
            f"From the catalog below, recommend up to {limit} products the customer is most likely to like. "
            f"Return only the exact product names, one per line.\n\n"
            f"Catalog:\n" + '\n'.join(candidate_lines)
        )

        response_text = _call_groq(prompt=prompt, max_tokens=220)
        selected_names = _parse_ai_items(response_text, limit=limit)

        recommendations = []
        for name in selected_names:
            matched = Product.objects.filter(name__iexact=name).first()
            if matched and matched.id != product.id:
                recommendations.append(matched)
            if len(recommendations) >= limit:
                break

        if recommendations:
            return recommendations

    except RuntimeError:
        pass
    except Exception as exc:
        logger.error('Error fetching AI recommendations: %s', exc)

    return get_product_recommendations(product, limit)


# ---------- Product retrieval (keyword-scored, no vector DB needed at this scale) ----------
# Defined BEFORE _classify_message_intent because the classifier calls it
# as a fallback signal.

# Expanded stopword list — includes common filler words that previously
# caused false-positive product matches (e.g. "Is that all" matching
# "TRX All-in-One..." because "all" was treated as a meaningful token).
_STOPWORDS = {
    'the', 'a', 'an', 'is', 'are', 'do', 'does', 'you', 'your', 'i', 'me', 'my',
    'have', 'has', 'want', 'need', 'for', 'of', 'to', 'in', 'on', 'with', 'and',
    'or', 'what', 'which', 'show', 'find', 'looking', 'please', 'can', 'could',
    'all', 'any', 'some', 'yes', 'no', 'not', 'that', 'this', 'these', 'those',
    'was', 'were', 'been', 'will', 'would', 'should', 'about', 'just', 'only',
    'more', 'most', 'than', 'then', 'there', 'here', 'how', 'why', 'it', 'its',
    'am', 'be', 'so', 'if', 'but', 'as', 'at', 'by', 'we', 'us', 'ok', 'okay',
}


def _tokenize(text):
    # Require length >= 3 so short/common fragments ("all", "is", "ok") never
    # count as a meaningful match signal, even if they slip past stopwords.
    return {w for w in re.findall(r'[a-z0-9]+', text.lower()) if w not in _STOPWORDS and len(w) >= 3}


def _retrieve_relevant_products(message, limit=10):
    """Score cached catalog entries by keyword overlap; return top matching display lines."""
    query_tokens = _tokenize(message)
    if not query_tokens:
        return []

    catalog_items = _get_cached_catalog()
    scored = []
    for item in catalog_items:
        item_tokens = _tokenize(item['search_text'])
        overlap = len(query_tokens & item_tokens)
        if overlap > 0:
            scored.append((overlap, item['display']))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [display for _, display in scored[:limit]]


def _retrieve_for_comparison(message, limit_each=5):
    """
    If the message is an explicit comparison ("X vs Y" / "compare X and Y"),
    search each side separately so both named items have a chance to appear,
    rather than whichever happens to score highest overall.
    """
    split_pattern = re.compile(r'\bcompare\b|\bvs\.?\b|\bversus\b|\bor\b', re.IGNORECASE)
    parts = [p.strip() for p in split_pattern.split(message) if p.strip()]

    if len(parts) < 2:
        return None  # not a clear comparison — let normal retrieval handle it

    combined = []
    seen = set()
    for part in parts:
        for display in _retrieve_relevant_products(part, limit=limit_each):
            if display not in seen:
                seen.add(display)
                combined.append(display)
    return combined or None


# ---------- Intent detection ----------

_GREETING_PATTERNS = re.compile(
    r'^\s*(hi|hii+|hello|hey|yo|sup|good\s*(morning|afternoon|evening|day))\s*[!.?]*\s*$',
    re.IGNORECASE
)

_SMALLTALK_PATTERNS = re.compile(
    r'^\s*(thanks?|thank\s*you|thx|ty|ok(ay)?|cool|nice|great|lol|haha|bye|goodbye|see\s*ya|'
    r'how\s*are\s*you|what\'?s\s*up|good\s*(bot|job))\s*[!.?]*\s*$',
    re.IGNORECASE
)

_KNOWLEDGE_KEYWORDS = re.compile(
    r'\b(shipping|delivery|deliver|return|refund|exchange|policy|track|tracking|order\s*status|'
    r'payment|pay|checkout|warranty|faq|contact|support|how\s*long|when\s*will)\b',
    re.IGNORECASE
)

_PRODUCT_KEYWORDS = re.compile(
    r'\b(product|item|price|cost|buy|purchase|cheap|expensive|discount|deal|'
    r'have|show|find|search|looking\s*for|recommend|gift|compare|stock|available|'
    r'category|categories)\b',
    re.IGNORECASE
)

# Frustration / escalation signals — routed to a direct, non-AI response
# pointing at human support, rather than looping the customer through Groq.
_ESCALATION_PATTERNS = re.compile(
    r'\b(speak\s*to\s*(a\s*)?(human|person|agent|someone)|talk\s*to\s*(a\s*)?(human|person|agent)|'
    r'human\s*support|real\s*person|this\s*is\s*(useless|broken|not\s*working)|'
    r'i\s*want\s*a\s*refund\s*now|complaint|frustrated|not\s*helpful|not\s*helping)\b',
    re.IGNORECASE
)

# Price-manipulation attempts — handled with a firm, canned reply rather
# than letting the model improvise a discount.
_PRICE_MANIPULATION_PATTERNS = re.compile(
    r'\b(give\s*me\s*a\s*discount|lower\s*the\s*price|reduce\s*the\s*price|'
    r'sell\s*(it|this)\s*(for|at)\s*(half|cheaper)|can\s*you\s*discount|price\s*match|'
    r'negotiate|haggle)\b',
    re.IGNORECASE
)

# Order lookup — routed to a direct database query, never to the AI model,
# since order status/tracking must never be guessed or hallucinated.
_ORDER_LOOKUP_PATTERNS = re.compile(
    r'\b(where\s*is\s*my\s*order|track\s*my\s*order|my\s*order\s*status|'
    r'status\s*of\s*my\s*order|check\s*my\s*order|my\s*orders?|order\s*#?\s*\d+)\b',
    re.IGNORECASE
)


def _extract_order_id(message):
    """Pull a numeric order ID out of a message like 'order #1234' or 'order 1234'."""
    match = re.search(r'#?\s*(\d{1,10})', message)
    return int(match.group(1)) if match else None


def _get_order_lookup_response(message, user):
    """
    Answer order-status questions directly from the database — never via
    the AI model — so figures like status, tracking number, and totals are
    always exactly what's actually in the Order table, never guessed.
    Scoped strictly to `user` so one customer can never see another's order
    by guessing an ID.
    """
    if user is None or not getattr(user, 'is_authenticated', False):
        return "You'll need to be logged in for me to check your order details — please log in and try again."

    from .models import Order

    order_id = _extract_order_id(message)

    if order_id:
        order = Order.objects.filter(user=user, id=order_id).first()
        if not order:
            return f"I couldn't find order #{order_id} on your account. Please double-check the order number."

        lines = [f"Order #{order.id} — Status: {order.get_status_display()}"]
        if order.tracking_number:
            lines.append(f"Tracking number: {order.tracking_number}")
        if order.shipped_date:
            lines.append(f"Shipped: {order.shipped_date.strftime('%b %d, %Y')}")
        if order.delivered_date:
            lines.append(f"Delivered: {order.delivered_date.strftime('%b %d, %Y')}")
        lines.append(f"Payment status: {order.get_payment_status_display()}")
        lines.append(f"Total: ₦{order.total:,.2f}")
        return '\n'.join(lines)

    orders = Order.objects.filter(user=user).order_by('-created_at')[:5]
    if not orders:
        return "You don't have any orders yet."

    lines = ["Here are your recent orders:"]
    for o in orders:
        lines.append(f"- Order #{o.id}: {o.get_status_display()} (₦{o.total:,.2f})")
    lines.append("Tell me an order number for more details.")
    return '\n'.join(lines)


def _classify_message_intent(message):
    """Returns one of: 'greeting', 'smalltalk', 'escalation', 'price_manipulation',
    'order_lookup', 'knowledge', 'product', 'other'"""
    text = message.strip()
    if _GREETING_PATTERNS.match(text):
        return 'greeting'
    if _SMALLTALK_PATTERNS.match(text):
        return 'smalltalk'
    if _ESCALATION_PATTERNS.search(text):
        return 'escalation'
    if _PRICE_MANIPULATION_PATTERNS.search(text):
        return 'price_manipulation'
    if _ORDER_LOOKUP_PATTERNS.search(text):
        return 'order_lookup'
    if _KNOWLEDGE_KEYWORDS.search(text):
        return 'knowledge'
    if _PRODUCT_KEYWORDS.search(text):
        return 'product'
    # Fallback: does this message actually match something in the catalog?
    # Covers bare product names/categories/brands ("headphones", "samsung",
    # "a14") that a static keyword list can never fully anticipate. Requires
    # a real token match (see _tokenize's stopword/length filtering above)
    # so generic words like "all" or "that" can't trigger a false positive.
    if _retrieve_relevant_products(text, limit=1):
        return 'product'
    return 'other'


# ---------- Site knowledge base (shipping/returns/FAQ/etc.) ----------
# Move this to a DB model later if it grows past a handful of entries.

SITE_KNOWLEDGE = {
    'shipping': "Standard delivery within Nigeria takes 2-5 business days. Lagos same-city orders may arrive within 24-48 hours.",
    'returns': "Items can be returned within 14 days of delivery if unused and in original packaging. Refunds are processed within 5-7 business days.",
    'payment': "We accept card payments, bank transfer, and pay-on-delivery in select areas.",
    'tracking': "Once shipped, you'll receive a tracking number by email. You can also check order status in your account under 'My Orders'.",
    'warranty': "Electronics carry the manufacturer's standard warranty; check the product page for specific terms.",
    'support': "For anything not covered here, reach our support team via the Contact page.",
}

# Per-order lookups ("where is my order #1234") are handled by the
# order_lookup intent in _get_order_lookup_response, scoped to request.user.

_KNOWLEDGE_KEYWORD_MAP = {
    'shipping': ['shipping', 'delivery', 'deliver', 'how long', 'when will'],
    'returns': ['return', 'refund', 'exchange'],
    'payment': ['payment', 'pay', 'checkout'],
    'tracking': ['track', 'tracking', 'order status'],
    'warranty': ['warranty'],
    'support': ['contact', 'support', 'faq'],
}


def _get_relevant_knowledge(message):
    """Keyword-match the message against the site knowledge base."""
    text = message.lower()
    matches = []
    for key, kws in _KNOWLEDGE_KEYWORD_MAP.items():
        if any(kw in text for kw in kws):
            matches.append(SITE_KNOWLEDGE[key])
    return matches


# ---------- Conversation history (session-based, no new DB table needed) ----------

CHAT_HISTORY_SESSION_KEY = 'redcart_chat_history'
MAX_HISTORY_TURNS = 4  # keep last 4 exchanges (8 messages)


def get_chat_history(session):
    return session.get(CHAT_HISTORY_SESSION_KEY, [])


def append_chat_history(session, role, content):
    history = session.get(CHAT_HISTORY_SESSION_KEY, [])
    history.append({'role': role, 'content': content})
    history = history[-(MAX_HISTORY_TURNS * 2):]
    session[CHAT_HISTORY_SESSION_KEY] = history
    session.modified = True


def clear_chat_history(session):
    if CHAT_HISTORY_SESSION_KEY in session:
        del session[CHAT_HISTORY_SESSION_KEY]
        session.modified = True


def _history_hash(history):
    """Short hash of the conversation history, used to scope the response cache
    so one user's context-dependent answer can't leak to a different
    conversation asking the same bare message (e.g. two people typing
    'headphones' with different prior context)."""
    if not history:
        return 'no-history'
    raw = json.dumps(history, sort_keys=True)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:12]


# ---------- Rate limiting (per-session, in-memory via session storage) ----------

RATE_LIMIT_SESSION_KEY = 'redcart_chat_timestamps'
RATE_LIMIT_MAX_MESSAGES = 15
RATE_LIMIT_WINDOW_SECONDS = 60


def _check_rate_limit(session):
    """
    Returns True if the request is within the allowed rate, False if the
    session has sent too many messages in the recent window.
    No-op (always allowed) when session is None.
    """
    if session is None:
        return True

    now = time.time()
    timestamps = session.get(RATE_LIMIT_SESSION_KEY, [])
    timestamps = [t for t in timestamps if now - t < RATE_LIMIT_WINDOW_SECONDS]

    if len(timestamps) >= RATE_LIMIT_MAX_MESSAGES:
        session[RATE_LIMIT_SESSION_KEY] = timestamps
        session.modified = True
        return False

    timestamps.append(now)
    session[RATE_LIMIT_SESSION_KEY] = timestamps
    session.modified = True
    return True


# ---------- Main chat entry point ----------

def _answer_without_ai(intent, message):
    """A useful reply from the store's own data when no AI model can answer."""
    if intent == 'knowledge':
        chunks = rag.retrieve_relevant_chunks(message, top_k=2)
        if chunks:
            policy = '\n\n'.join(text for _, text in chunks)
            return f'Our assistant is busy, so here is what our store policy says:\n\n{policy}'
    if intent == 'product':
        items = _retrieve_relevant_products(message, limit=5)
        if items:
            listing = '\n'.join(f'- {item}' for item in items)
            return f'Our assistant is busy, but these items from the store may help:\n\n{listing}'
    return prompts.UNAVAILABLE_RESPONSE


def get_ai_chat_response(message, session=None, limit=4, user=None):
    """
    Build an AI chat response with intent-aware retrieval and conversation memory.

    Args:
        message: the customer's chat message
        session: Django request.session — pass this to enable multi-turn memory,
                 per-session rate limiting, and cache scoping.
                 If omitted, the bot behaves statelessly (no memory, no rate limit).
        limit: max products to recommend in product-intent replies
        user: request.user — pass this (only when authenticated) to enable
              real order lookups. If omitted or not authenticated, order
              lookup questions get a "please log in" response instead.
    """
    if not _check_rate_limit(session):
        return prompts.RATE_LIMIT_RESPONSE

    intent = _classify_message_intent(message)
    history = get_chat_history(session) if session is not None else []

    # Fast, deterministic responses that don't need (and shouldn't risk) an
    # AI-generated reply.
    if intent == 'escalation':
        response_text = prompts.ESCALATION_RESPONSE_TEMPLATE.format(
            support_line=SITE_KNOWLEDGE['support']
        )
        if session is not None:
            append_chat_history(session, 'user', message)
            append_chat_history(session, 'assistant', response_text)
        logger.info('Chat intent=escalation message=%r', message[:200])
        return response_text

    if intent == 'price_manipulation':
        response_text = prompts.PRICE_MANIPULATION_RESPONSE
        if session is not None:
            append_chat_history(session, 'user', message)
            append_chat_history(session, 'assistant', response_text)
        logger.info('Chat intent=price_manipulation message=%r', message[:200])
        return response_text

    if intent == 'order_lookup':
        response_text = _get_order_lookup_response(message, user)
        if session is not None:
            append_chat_history(session, 'user', message)
            append_chat_history(session, 'assistant', response_text)
        logger.info('Chat intent=order_lookup message=%r', message[:200])
        return response_text

    logger.info('Chat intent=%s message=%r', intent, message[:200])

    # Cache is scoped to (message + conversation history) so a context-dependent
    # answer for one session is never served to a different session/context.
    cache_key = None
    if intent not in ('greeting', 'smalltalk'):  # these are cheap enough not to bother caching
        cache_key = f"{message.lower().strip()}::{_history_hash(history)}"
        cached = _AI_RESPONSE_CACHE.get(cache_key)
        if cached and time.time() - cached['time'] < 600:
            return cached['response']

    response_text = ''

    try:
        if intent in ('greeting', 'smalltalk'):
            system_msg = prompts.greeting_smalltalk_prompt()
            messages = [{'role': 'system', 'content': system_msg}] + history + [
                {'role': 'user', 'content': message}
            ]
            max_tokens = 80
            response_text = _call_groq(messages=messages, max_tokens=max_tokens)

        elif intent == 'knowledge':
            chunks = rag.retrieve_relevant_chunks(message, top_k=3)
            if chunks:
                system_msg = prompts.rag_prompt(chunks)
            else:
                # Nothing matched in the knowledge base — fall back to the
                # old static SITE_KNOWLEDGE dict as a safety net, then to an
                # honest "don't know" if even that has nothing.
                knowledge = _get_relevant_knowledge(message)
                knowledge_text = '\n'.join(knowledge) if knowledge else (
                    "No specific policy on file for this — direct them to Contact support."
                )
                system_msg = prompts.knowledge_prompt(knowledge_text)
            messages = [{'role': 'system', 'content': system_msg}] + history + [
                {'role': 'user', 'content': message}
            ]
            max_tokens = 200
            response_text = _call_groq(messages=messages, max_tokens=max_tokens)

        elif intent == 'product':
            comparison_items = _retrieve_for_comparison(message)
            relevant_items = comparison_items or _retrieve_relevant_products(message, limit=10)
            if not relevant_items:
                all_items = _get_cached_catalog()
                if not all_items:
                    return prompts.CATALOG_EMPTY_RESPONSE
                relevant_items = [item['display'] for item in all_items[:10]]

            catalog_text = '\n'.join(relevant_items)
            system_msg = prompts.product_prompt(catalog_text)
            messages = [{'role': 'system', 'content': system_msg}] + history + [
                {'role': 'user', 'content': message}
            ]
            # Raised from 320 -> 450: lists of 6+ items were being cut off mid-line.
            max_tokens = 450
            response_text = _call_groq(messages=messages, max_tokens=max_tokens)

        else:  # intent == 'other'
            system_msg = prompts.fallback_prompt()
            messages = [{'role': 'system', 'content': system_msg}] + history + [
                {'role': 'user', 'content': message}
            ]
            max_tokens = 100
            response_text = _call_groq(messages=messages, max_tokens=max_tokens)

        # If the response looks cut off/broken, retry once with the same
        # messages and token budget before giving up — this stops a one-off
        # Groq hiccup from ever being cached or shown to the customer.
        # (No reply at all means every model is full or down; asking again would waste requests.)
        if response_text and _looks_incomplete(response_text):
            logger.warning('Groq returned a suspiciously short/incomplete response (%r); retrying once.', response_text)
            response_text = _call_groq(messages=messages, max_tokens=max_tokens)

        if _looks_incomplete(response_text):
            logger.error('Groq gave no complete reply (%r); answering without AI.', response_text)
            return _answer_without_ai(intent, message)

        if response_text and session is not None:
            append_chat_history(session, 'user', message)
            append_chat_history(session, 'assistant', response_text)

        if response_text:
            if cache_key:
                _AI_RESPONSE_CACHE[cache_key] = {'response': response_text, 'time': time.time()}
                if len(_AI_RESPONSE_CACHE) > 100:
                    oldest_key = min(_AI_RESPONSE_CACHE.keys(), key=lambda k: _AI_RESPONSE_CACHE[k]['time'])
                    del _AI_RESPONSE_CACHE[oldest_key]
            return response_text

    except RuntimeError:
        pass
    except Exception as exc:
        logger.error('AI chat failed: %s', exc)

    return prompts.UNAVAILABLE_RESPONSE


# ============ ANALYTICS UTILITIES ============

def track_product_view(product, user=None):
    """Track product views for analytics"""
    from .models import ProductView
    ProductView.objects.create(product=product, user=user)


def get_trending_products(days=30, limit=10):
    """Get trending products based on views"""
    from .models import ProductView
    from django.utils import timezone
    from datetime import timedelta
    from django.db.models import Count

    recent_date = timezone.now() - timedelta(days=days)

    return ProductView.objects.filter(
        viewed_at__gte=recent_date
    ).values('product').annotate(
        view_count=Count('id')
    ).order_by('-view_count')[:limit]


# ============ PAGINATION UTILITIES ============

def paginate_queryset(queryset, page, items_per_page=None):
    """
    Paginate a queryset

    Returns:
        (paginated_items, total_pages, current_page) tuple
    """
    if items_per_page is None:
        items_per_page = settings.ITEMS_PER_PAGE

    total_items = queryset.count()
    total_pages = (total_items + items_per_page - 1) // items_per_page

    start = (page - 1) * items_per_page
    end = start + items_per_page

    paginated = queryset[start:end]

    return paginated, total_pages, page