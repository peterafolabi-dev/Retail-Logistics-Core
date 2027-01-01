"""
Utility functions for RedCart e-commerce
"""
import json
import os
import re
import requests
from urllib.parse import quote

from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.conf import settings
from django.utils.html import strip_tags
from .models import EmailLog, EmailTemplate, Product
import logging

logger = logging.getLogger(__name__)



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
            elif 'gpt-oss' in model:  # it thinks first, and the thinking counts as tokens
                payload.update(max_tokens=max_tokens + 400, reasoning_effort='low', include_reasoning=False)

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