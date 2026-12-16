import logging
import hashlib
import hmac
import hmac

from django.shortcuts import render, redirect, get_object_or_404
from django.db.models import Q, F
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.contrib import messages, auth
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.contrib.auth.decorators import login_required
from django.utils import timezone
from datetime import timedelta
from django.views.decorators.csrf import csrf_exempt
from django.core.mail import send_mail, EmailMultiAlternatives
from django.template.loader import render_to_string
import json
import traceback
import urllib.request
import urllib.error
from decimal import Decimal, InvalidOperation
import uuid
import time

from django.urls import reverse
from django.http import JsonResponse, HttpResponse
from .models import Product, Comment, Order, OrderItem, Wishlist, AbandonedCart, Coupon, Review, Wallet, WalletTransaction, UserAddress, ChatConversation, ChatMessage, ProductAuthentication, PaymentAttempt, FirebaseIdentity, InventoryLog
from .ai_descriptions import generate_description
from .utils import get_product_recommendations_ai, get_ai_chat_response, send_order_confirmation_email
from . import fraud_detection
from . import login_rewards
from . import referrals
from django.conf import settings
from decouple import config

from django.views.decorators.http import require_http_methods, require_POST
from django.core.paginator import Paginator
from django.db.models import Count, Avg
from django.core.cache import cache
from .models import Notification, UserNotificationSettings, PushNotificationSubscription, SystemAlert, NotificationLog
from functools import wraps
from urllib.parse import urlencode
from django.utils.http import url_has_allowed_host_and_scheme
from django.contrib.auth.views import redirect_to_login


def cart_login_required(view_func):
    """Shopping cart and checkout are for signed-in customers only.

    Guests are sent to the login page and returned to the same URL afterwards,
    so an "Add to cart" click completes once they have signed in.
    """
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if request.user.is_authenticated:
            return view_func(request, *args, **kwargs)
        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.content_type == 'application/json':
            return JsonResponse({'success': False, 'error': 'Please sign in to continue.', 'login_url': reverse('products:login')}, status=401)
        messages.info(request, 'Please sign in to add items to your cart and check out.')
        return redirect_to_login(request.get_full_path(), reverse('products:login'))
    return wrapper

logger = logging.getLogger(__name__)


def _masked_ip(value):
    if not isinstance(value, str):
        return None
    if ':' in value:
        parts = value.split(':')
        return ':'.join(parts[:2]) + ':...'
    parts = value.split('.')
    return '.'.join(parts[:2] + ['x', 'x']) if len(parts) == 4 else 'masked'


def _sanitize_shodan_match(match):
    location = match.get('location') or {}
    return {
        'ip': _masked_ip(match.get('ip_str')),
        'port': match.get('port') if isinstance(match.get('port'), int) else None,
        'transport': str(match.get('transport', 'tcp'))[:8],
        'country': str(location.get('country_name', 'Unknown'))[:64],
        'city': str(location.get('city', 'Unknown'))[:64],
        'org': str(match.get('org', 'Unknown'))[:80],
        'timestamp': str(match.get('timestamp', ''))[:32],
    }


def _sync_abandoned_cart(request, cart):
    if not request.user.is_authenticated:
        return

    if cart:
        AbandonedCart.objects.update_or_create(
            user=request.user,
            defaults={
                'cart_data': cart,
                'active': True,
            }
        )
    else:
        AbandonedCart.objects.filter(user=request.user, active=True).update(active=False)


def require_login_with_message(view_func):
    """Decorator that ensures the user is authenticated, adds a friendly
    message, and redirects to the login page with `next` set to the original path.
    Use this as the outer decorator above `@login_required`.
    """
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            messages.info(request, 'Please log in to continue')
            login_url = reverse('products:login')
            next_url = request.get_full_path()
            return redirect(f"{login_url}?next={next_url}")
        return view_func(request, *args, **kwargs)
    return _wrapped_view


# ============ FIREBASE AUTH ============

class FirebaseTokenError(ValueError):
    pass


class FirebaseVerificationUnavailable(RuntimeError):
    pass


def _verify_firebase_id_token(id_token):
    """Verify Firebase RS256 signature and all project/identity claims."""
    import jwt
    import requests

    project_id = getattr(settings, 'FIREBASE_PROJECT_ID', '').strip()
    if not project_id:
        raise FirebaseVerificationUnavailable('Firebase project is not configured.')
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError as exc:
        raise FirebaseTokenError('Invalid Firebase token.') from exc
    if header.get('alg') != 'RS256' or not header.get('kid'):
        raise FirebaseTokenError('Invalid Firebase signing key.')

    cache_key = f'firebase_secure_token_jwks:{project_id}'
    jwks = cache.get(cache_key)
    if not jwks:
        try:
            response = requests.get(
                'https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com',
                timeout=5,
            )
            response.raise_for_status()
            jwks = response.json().get('keys', [])
            if not isinstance(jwks, list) or not jwks:
                raise ValueError('No Firebase signing keys returned.')
            cache.set(cache_key, jwks, 3600)
        except Exception as exc:
            raise FirebaseVerificationUnavailable('Firebase signing keys are unavailable.') from exc

    jwk_data = next((item for item in jwks if isinstance(item, dict) and item.get('kid') == header['kid']), None)
    if not jwk_data:
        cache.delete(cache_key)
        raise FirebaseTokenError('Unknown Firebase signing key.')
    try:
        signing_key = jwt.PyJWK.from_dict(jwk_data, algorithm='RS256').key
        claims = jwt.decode(
            id_token,
            signing_key,
            algorithms=['RS256'],
            audience=project_id,
            issuer=f'https://securetoken.google.com/{project_id}',
            options={'require': ['exp', 'iat', 'sub', 'aud', 'iss']},
            leeway=30,
        )
    except jwt.PyJWTError as exc:
        raise FirebaseTokenError('Invalid Firebase token claims.') from exc

    email = claims.get('email')
    uid = claims.get('sub')
    if not isinstance(email, str) or not email.strip() or claims.get('email_verified') is not True:
        raise FirebaseTokenError('A verified email is required.')
    if not isinstance(uid, str) or not uid or len(uid) > 128:
        raise FirebaseTokenError('Invalid Firebase user identity.')
    return {'uid': uid, 'email': email.strip(), 'name': str(claims.get('name', ''))[:150]}


@csrf_exempt
def firebase_auth_callback(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method.'}, status=405)
    payload = _request_payload(request)
    if payload is None:
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    id_token = payload.get('token')
    if not isinstance(id_token, str) or not id_token or len(id_token) > 12000:
        return JsonResponse({'success': False, 'error': 'A valid token is required.'}, status=400)

    try:
        identity_claims = _verify_firebase_id_token(id_token)
    except FirebaseTokenError:
        return JsonResponse({'success': False, 'error': 'Firebase token is invalid or the email is not verified.'}, status=401)
    except FirebaseVerificationUnavailable:
        logger.exception('Firebase token verification is unavailable')
        return JsonResponse({'success': False, 'error': 'Sign-in is temporarily unavailable.'}, status=503)

    email = identity_claims['email']
    uid = identity_claims['uid']
    try:
        with transaction.atomic():
            identity = FirebaseIdentity.objects.select_for_update().select_related('user').filter(firebase_uid=uid).first()
            if identity:
                if identity.email.casefold() != email.casefold() or identity.user.email.casefold() != email.casefold():
                    return JsonResponse({'success': False, 'error': 'This sign-in identity conflicts with the linked account.'}, status=409)
                user = identity.user
                created = False
            else:
                user = User.objects.select_for_update().filter(email__iexact=email).first()
                created = user is None
                if user is None:
                    base_username = email.split('@', 1)[0][:140] or 'customer'
                    username = base_username
                    suffix = 1
                    while User.objects.filter(username=username).exists():
                        username = f'{base_username[:130]}{suffix}'
                        suffix += 1
                    user = User.objects.create_user(username=username, email=email, password=None)
                if FirebaseIdentity.objects.filter(user=user).exists():
                    return JsonResponse({'success': False, 'error': 'A different Firebase identity is already linked to this account.'}, status=409)
                FirebaseIdentity.objects.create(user=user, firebase_uid=uid, email=email)

            if not user.is_active:
                return JsonResponse({'success': False, 'error': 'This account is inactive.'}, status=403)
            if identity_claims['name'] and not user.first_name:
                parts = identity_claims['name'].split(' ', 1)
                user.first_name = parts[0]
                user.last_name = parts[1] if len(parts) > 1 else ''
                user.save(update_fields=['first_name', 'last_name'])
    except IntegrityError:
        return JsonResponse({'success': False, 'error': 'This Firebase identity or email is already linked to another account.'}, status=409)

    user.backend = 'django.contrib.auth.backends.ModelBackend'
    login(request, user)
    messages.success(request, f"Welcome back, {user.first_name or user.username}!")
    return JsonResponse({'success': True, 'created': created, 'email': email, 'redirect': '/products/'})


def _get_paystack_callback_url(request):
    configured = getattr(settings, 'PAYSTACK_CALLBACK_URL', '').strip()
    if configured:
        return configured.rstrip('/') + '/'

    site_url = getattr(settings, 'SITE_URL', '').strip().rstrip('/')
    if site_url:
        return f'{site_url}/payments/callback/'

    return request.build_absolute_uri('/payments/callback/')


def _calculate_insurance_cost(total_after_coupon, insurance_opted):
    if insurance_opted and total_after_coupon >= 200000:
        return round(total_after_coupon * 0.005, 2)
    return 0.0


class PurchaseValidationError(ValueError):
    pass


def _retry_sqlite_lock(operation, attempts=6):
    """SQLite has no row-level FOR UPDATE; retry transient writer contention in dev/tests."""
    for retry in range(attempts):
        try:
            return operation()
        except DatabaseError as exc:
            if connection.vendor != 'sqlite' or 'locked' not in str(exc).lower() or retry == attempts - 1:
                raise
            time.sleep(0.025 * (retry + 1))


def _current_unit_price(product):
    return Decimal(str(product.sale_price if product.has_active_sale else product.price)).quantize(Decimal('0.01'))


def _capture_purchase(request, address_id, insurance_opted=False, lock_products=False):
    """Build a purchase from current database prices, never browser totals/prices."""
    cart = request.session.get('cart', {})
    if not isinstance(cart, dict) or not cart:
        raise PurchaseValidationError('Your cart is empty.')

    normalized = []
    for product_id, item_data in cart.items():
        try:
            product_pk = int(product_id)
            raw_quantity = item_data.get('quantity', 1) if isinstance(item_data, dict) else item_data
            quantity = int(raw_quantity)
        except (TypeError, ValueError, AttributeError):
            raise PurchaseValidationError('Your cart contains an invalid item.')
        if quantity < 1 or quantity > 10000:
            raise PurchaseValidationError('Please choose a valid quantity.')
        normalized.append((product_pk, quantity))

    products = {}
    queryset = Product.objects.filter(pk__in=[pk for pk, _ in normalized]).order_by('pk')
    if lock_products:
        queryset = queryset.select_for_update()
    products = {product.pk: product for product in queryset}
    if len(products) != len(normalized):
        raise PurchaseValidationError('A product in your cart is no longer available.')

    lines = []
    subtotal = Decimal('0.00')
    for product_pk, quantity in normalized:
        product = products[product_pk]
        if product.available_stock < quantity:
            raise PurchaseValidationError(f'Only {max(product.available_stock, 0)} of {product.name} are available.')
        unit_price = _current_unit_price(product)
        subtotal += unit_price * quantity
        lines.append({'product_id': product.pk, 'quantity': quantity, 'unit_price': str(unit_price)})

    coupon_code, coupon_discount_float = _get_coupon_values(request, float(subtotal))
    coupon_discount = Decimal(str(coupon_discount_float)).quantize(Decimal('0.01'))
    total_after_coupon = max(subtotal - coupon_discount, Decimal('0.00'))
    insurance_cost = Decimal(str(_calculate_insurance_cost(float(total_after_coupon), insurance_opted))).quantize(Decimal('0.01'))
    amount = total_after_coupon + insurance_cost

    try:
        address_id = int(address_id)
    except (TypeError, ValueError):
        raise PurchaseValidationError('Please choose a valid delivery address.')
    address = UserAddress.objects.filter(pk=address_id, user=request.user).first()
    if address is None:
        raise PurchaseValidationError('Please choose a valid delivery address.')

    return {
        'items': lines,
        'subtotal': str(subtotal),
        'discount': str(coupon_discount),
        'coupon_code': coupon_code,
        'insurance_opted': bool(insurance_opted and insurance_cost > 0),
        'insurance_cost': str(insurance_cost),
        'amount': amount,
        'address': address,
        'shipping_snapshot': {
            'full_name': address.full_name,
            'phone': address.phone,
            'street_address': address.street_address,
            'city': address.city,
            'state': address.state,
            'postal_code': address.postal_code,
            'country': address.country,
        },
    }


def _decrement_stock_locked(product_id, quantity):
    """Atomically decrement a locked row and refuse oversells on all DB backends."""
    product = Product.objects.select_for_update().get(pk=product_id)
    if product.stock_quantity is None:
        filters = {'stock_quantity__isnull': True, 'stock__gte': quantity}
        field = 'stock'
    else:
        filters = {'stock_quantity__gte': quantity}
        field = 'stock_quantity'
    updated = Product.objects.filter(pk=product_id, **filters).update(**{field: F(field) - quantity})
    if not updated:
        raise PurchaseValidationError(f'Not enough stock for {product.name}. Please update your cart.')
    InventoryLog.objects.create(product=product, quantity_changed=-quantity, reason='sale')
    return product


def _create_order_from_purchase(user, purchase, *, paid, payment_attempt=None, idempotency_key=None):
    address = purchase['address']
    order = Order.objects.create(
        user=user,
        shipping_address=address,
        shipping_address_snapshot=purchase.get('shipping_snapshot', {}),
        payment_attempt=payment_attempt,
        idempotency_key=idempotency_key,
        subtotal=float(purchase['subtotal']),
        discount=float(purchase['discount']),
        insurance_opted=purchase['insurance_opted'],
        insurance_cost=float(purchase['insurance_cost']),
        is_paid=paid,
        payment_status='paid' if paid else 'unpaid',
        status='confirmed' if paid else 'pending',
        escrow_status='held' if paid else 'pending',
    )
    for line in purchase['items']:
        product = _decrement_stock_locked(line['product_id'], line['quantity'])
        OrderItem.objects.create(
            order=order,
            product=product,
            quantity=line['quantity'],
            price=float(Decimal(line['unit_price'])),
        )
    return order


def _paystack_initialize(request, attempt, channels=None):
    if not settings.PAYSTACK_SECRET_KEY:
        raise PurchaseValidationError('Online payments are temporarily unavailable.')
    import requests
    payload = {
        'email': attempt.email,
        'amount': int(attempt.amount * 100),
        'currency': attempt.currency,
        'reference': attempt.reference,
        # This callback dispatches from the server-stored attempt kind. Do not
        # send a client-selected payment type to Paystack or trust it on return.
        'callback_url': _get_paystack_callback_url(request),
        'metadata': {'payment_attempt_id': attempt.pk, 'payment_kind': attempt.kind},
    }
    if channels:
        payload['channels'] = channels
    response = requests.post(
        'https://api.paystack.co/transaction/initialize',
        headers={'Authorization': f'Bearer {settings.PAYSTACK_SECRET_KEY}', 'Content-Type': 'application/json'},
        json=payload,
        timeout=15,
    )
    response.raise_for_status()
    data = response.json()
    transaction_data = data.get('data') or {}
    if not data.get('status') or transaction_data.get('reference') != attempt.reference or not transaction_data.get('authorization_url'):
        raise PurchaseValidationError('Paystack could not initialize this payment.')
    return transaction_data['authorization_url']


def _request_payload(request):
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (UnicodeDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


@require_POST
@cart_login_required
def paystack_checkout_initialize(request):
    payload = _request_payload(request)
    if payload is None:
        return JsonResponse({'success': False, 'error': 'Invalid request.'}, status=400)
    address_id = payload.get('shipping_address_id')
    insurance_opted = str(payload.get('insurance_opted', '')).lower() in {'true', '1', 'yes'}
    channel = payload.get('payment_channel', 'card')
    channel_map = {'card': ['card'], 'bank': ['bank'], 'ussd': ['ussd']}
    if channel not in channel_map:
        return JsonResponse({'success': False, 'error': 'Choose a valid payment method.'}, status=400)
    if not request.user.email:
        return JsonResponse({'success': False, 'error': 'Add an email to your account before paying.'}, status=400)

    try:
        purchase = _capture_purchase(request, address_id, insurance_opted)
    except PurchaseValidationError as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=400)

    attempt = PaymentAttempt.objects.create(
        user=request.user,
        kind='checkout',
        email=request.user.email.strip().lower(),
        amount=purchase['amount'],
        currency='NGN',
        expires_at=timezone.now() + timedelta(hours=24),
        cart_snapshot={
            'items': purchase['items'],
            'subtotal': purchase['subtotal'],
            'discount': purchase['discount'],
            'insurance_cost': purchase['insurance_cost'],
            'amount': str(purchase['amount']),
        },
        shipping_address=purchase['address'],
        shipping_snapshot=purchase['shipping_snapshot'],
        insurance_opted=purchase['insurance_opted'],
        coupon_code=purchase['coupon_code'] or '',
    )
    try:
        authorization_url = _paystack_initialize(request, attempt, channel_map[channel])
        attempt.status = 'initialized'
        attempt.save(update_fields=['status', 'updated_at'])
        return JsonResponse({'success': True, 'authorization_url': authorization_url})
    except Exception:
        logger.exception('Paystack initialization failed for attempt %s', attempt.pk)
        attempt.status = 'failed'
        attempt.save(update_fields=['status', 'updated_at'])
        return JsonResponse({'success': False, 'error': 'Online payment could not be started. Please try again.'}, status=503)


@require_POST
@login_required(login_url='products:login')
def wallet_topup_initialize(request):
    payload = _request_payload(request)
    if payload is None or not request.user.email:
        return JsonResponse({'success': False, 'error': 'A valid request and account email are required.'}, status=400)
    try:
        amount = Decimal(str(payload.get('amount', ''))).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'Enter a valid top-up amount.'}, status=400)
    if not amount.is_finite() or amount <= 0 or amount > Decimal('100000000.00'):
        return JsonResponse({'success': False, 'error': 'Enter a top-up amount greater than zero.'}, status=400)

    attempt = PaymentAttempt.objects.create(
        user=request.user,
        kind='wallet_topup',
        email=request.user.email.strip().lower(),
        amount=amount,
        currency='NGN',
        expires_at=timezone.now() + timedelta(hours=24),
        cart_snapshot={'purpose': 'wallet_topup'},
    )
    try:
        authorization_url = _paystack_initialize(request, attempt)
        attempt.status = 'initialized'
        attempt.save(update_fields=['status', 'updated_at'])
        return JsonResponse({'success': True, 'authorization_url': authorization_url})
    except Exception:
        logger.exception('Paystack wallet initialization failed for attempt %s', attempt.pk)
        attempt.status = 'failed'
        attempt.save(update_fields=['status', 'updated_at'])
        return JsonResponse({'success': False, 'error': 'Wallet top-up could not be started. Please try again.'}, status=503)


def _gateway_transaction(reference, *, timeout=15):
    if not settings.PAYSTACK_SECRET_KEY:
        raise PurchaseValidationError('Payment verification is not configured.')
    import requests
    response = requests.get(
        f'https://api.paystack.co/transaction/verify/{reference}',
        headers={'Authorization': f'Bearer {settings.PAYSTACK_SECRET_KEY}', 'Content-Type': 'application/json'},
        timeout=timeout,
    )
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict) or not result.get('status') or not isinstance(result.get('data'), dict):
        return None
    return result['data']


def _gateway_matches_attempt(data, attempt):
    if not isinstance(data, dict) or data.get('status') != 'success':
        return False
    customer = data.get('customer') or {}
    try:
        paid_kobo = int(data.get('amount'))
        expected_kobo = int(attempt.amount * 100)
    except (TypeError, ValueError, OverflowError):
        return False
    return (
        data.get('reference') == attempt.reference
        and str(data.get('currency', '')).upper() == attempt.currency
        and paid_kobo == expected_kobo
        and str(customer.get('email', '')).strip().lower() == attempt.email
    )


def _attempt_expired(attempt, now=None):
    now = now or timezone.now()
    expires_at = attempt.expires_at or (attempt.created_at + timedelta(hours=24))
    return expires_at <= now


def _record_attempt_state(attempt_id, state, *, reconciled=False):
    """Make lifecycle transitions under a row lock, preserving settled states."""
    with transaction.atomic():
        attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt_id)
        if attempt.status in {'paid', 'refund_required'}:
            return attempt.status
        if attempt.status == 'expired' and state == 'failed':
            state = 'expired'
        attempt.status = state
        fields = ['status', 'updated_at']
        if reconciled:
            attempt.last_reconciled_at = timezone.now()
            attempt.reconciliation_attempts += 1
            fields.extend(['last_reconciled_at', 'reconciliation_attempts'])
        attempt.save(update_fields=fields)
        return attempt.status


def _process_verified_attempt(attempt_id, gateway_data):
    """Process only a directly verified transaction against its stored intent."""
    attempt = PaymentAttempt.objects.get(pk=attempt_id)
    if attempt.status == 'paid':
        obj = (Order.objects.filter(payment_attempt=attempt).first()
               if attempt.kind == 'checkout'
               else WalletTransaction.objects.filter(payment_attempt=attempt).first())
        return 'paid', obj, False
    if attempt.status == 'refund_required':
        return 'refund_required', None, False

    gateway_status = gateway_data.get('status') if isinstance(gateway_data, dict) else None
    expired = _attempt_expired(attempt)
    if gateway_status in {'failed', 'abandoned'}:
        state = 'expired' if expired else 'failed'
        return _record_attempt_state(attempt.pk, state, reconciled=True), None, False
    if gateway_status != 'success':
        state = 'expired' if expired else attempt.status
        _record_attempt_state(attempt.pk, state, reconciled=True)
        return 'pending', None, False
    if not _gateway_matches_attempt(gateway_data, attempt):
        return _record_attempt_state(attempt.pk, 'reconciliation_required', reconciled=True), None, False
    if expired or attempt.status == 'expired':
        return _record_attempt_state(attempt.pk, 'refund_required', reconciled=True), None, False
    if attempt.kind not in {'checkout', 'wallet_topup'}:
        return _record_attempt_state(attempt.pk, 'reconciliation_required', reconciled=True), None, False

    if attempt.kind == 'checkout':
        order, created = _retry_sqlite_lock(lambda: _complete_checkout_attempt(attempt.pk))
        current = PaymentAttempt.objects.get(pk=attempt.pk)
        return current.status, order, created

    credited = _retry_sqlite_lock(lambda: _credit_wallet_attempt(attempt.pk))
    current = PaymentAttempt.objects.get(pk=attempt.pk)
    txn = WalletTransaction.objects.filter(payment_attempt=attempt).first()
    return current.status, txn, credited


def _purchase_from_attempt(attempt):
    snapshot = attempt.cart_snapshot
    address = attempt.shipping_address
    if not isinstance(snapshot, dict) or not address or address.user_id != attempt.user_id:
        raise PurchaseValidationError('The saved payment details are no longer valid.')
    try:
        subtotal = Decimal(str(snapshot['subtotal'])).quantize(Decimal('0.01'))
        discount = Decimal(str(snapshot['discount'])).quantize(Decimal('0.01'))
        insurance_cost = Decimal(str(snapshot['insurance_cost'])).quantize(Decimal('0.01'))
        amount = Decimal(str(snapshot['amount'])).quantize(Decimal('0.01'))
        lines = snapshot['items']
        computed_subtotal = Decimal('0.00')
        if not isinstance(lines, list) or not lines:
            raise ValueError('Missing item snapshot')
        for line in lines:
            product_id = int(line['product_id'])
            quantity = int(line['quantity'])
            unit_price = Decimal(str(line['unit_price'])).quantize(Decimal('0.01'))
            if product_id <= 0 or quantity <= 0 or unit_price < 0:
                raise ValueError('Invalid item snapshot')
            line['product_id'] = product_id
            line['quantity'] = quantity
            line['unit_price'] = str(unit_price)
            computed_subtotal += unit_price * quantity
        if computed_subtotal != subtotal or discount < 0 or discount > subtotal:
            raise ValueError('Invalid saved totals')
        if subtotal - discount + insurance_cost != amount or amount != attempt.amount or attempt.currency != 'NGN':
            raise ValueError('Saved payment amount mismatch')
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise PurchaseValidationError('The saved payment details are invalid.')
    return {
        'items': lines,
        'subtotal': str(subtotal),
        'discount': str(discount),
        'amount': amount,
        'insurance_opted': attempt.insurance_opted,
        'insurance_cost': str(insurance_cost),
        'address': address,
        'shipping_snapshot': attempt.shipping_snapshot,
    }


def _complete_checkout_attempt(attempt_id):
    try:
        with transaction.atomic():
            attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt_id)
            if attempt.status == 'paid':
                order = Order.objects.filter(payment_attempt=attempt).first()
                if order:
                    return order, False
                attempt.status = 'refund_required'
                attempt.save(update_fields=['status', 'updated_at'])
                return None, False
            if attempt.status == 'refund_required':
                return None, False
            if attempt.kind != 'checkout' or attempt.status not in {
                'pending', 'initialized', 'failed', 'reconciliation_required',
            }:
                raise PurchaseValidationError('This payment attempt is not ready to process.')
            if _attempt_expired(attempt):
                attempt.status = 'refund_required'
                attempt.save(update_fields=['status', 'updated_at'])
                return None, False
            try:
                purchase = _purchase_from_attempt(attempt)
            except PurchaseValidationError:
                attempt.status = 'refund_required'
                attempt.save(update_fields=['status', 'updated_at'])
                return None, False
            try:
                with transaction.atomic():
                    order = _create_order_from_purchase(
                        attempt.user, purchase, paid=True, payment_attempt=attempt,
                    )
                    attempt.status = 'paid'
                    attempt.save(update_fields=['status', 'updated_at'])
            except PurchaseValidationError:
                attempt.status = 'refund_required'
                attempt.save(update_fields=['status', 'updated_at'])
                return None, False
            transaction.on_commit(lambda: send_order_confirmation_email(order))
            return order, True
    except IntegrityError:
        order = Order.objects.filter(payment_attempt_id=attempt_id).first()
        if order:
            return order, False
        raise


@login_required(login_url='products:login')
def paystack_verify(request):
    reference = (request.GET.get('reference') or '').strip()
    attempt = PaymentAttempt.objects.filter(reference=reference, user=request.user, kind='checkout').first()
    if attempt is None:
        messages.error(request, 'This payment reference is not linked to your account.')
        return redirect('products:checkout')
    if attempt.status == 'paid':
        order = Order.objects.filter(payment_attempt=attempt).first()
        if order:
            return redirect('products:order-success', order_id=order.pk)
    try:
        data = _gateway_transaction(reference)
        state, order, created = _process_verified_attempt(attempt.pk, data)
    except Exception:
        logger.exception('Paystack verification or checkout processing failed for attempt %s', attempt.pk)
        messages.error(request, 'Payment verification is temporarily unavailable or requires support review.')
        return redirect('products:checkout')
    if state == 'paid' and order:
        request.session['cart'] = {}
        request.session.pop('checkout_idempotency_key', None)
        _sync_abandoned_cart(request, {})
        if created:
            messages.success(request, f'Payment successful. Order #{order.pk} is confirmed.')
        return redirect('products:order-success', order_id=order.pk)
    if state == 'refund_required':
        messages.error(request, 'Payment was received after its payment window or could not be fulfilled. Please contact support for a refund.')
    elif state == 'reconciliation_required':
        messages.error(request, 'Payment details require support review. Please do not pay again yet.')
    elif state in {'failed', 'expired'}:
        messages.error(request, 'Payment was not completed. You can start checkout again.')
    else:
        messages.error(request, 'Payment is not yet confirmed. Please try again shortly.')
    return redirect('products:checkout')


@login_required(login_url='products:login')
def paystack_callback(request):
    """Dispatch returns using the persisted attempt kind, never client input."""
    reference = (request.GET.get('reference') or '').strip()
    attempt = PaymentAttempt.objects.filter(reference=reference, user=request.user).first()
    if attempt is None:
        messages.error(request, 'This payment reference is not linked to your account.')
        return redirect('products:checkout')
    if attempt.kind == 'wallet_topup':
        return wallet_topup_verify(request)
    if attempt.kind == 'checkout':
        return paystack_verify(request)
    messages.error(request, 'This payment type cannot be processed.')
    return redirect('products:checkout')


@csrf_exempt
@require_POST
def paystack_webhook(request):
    """Accept signed Paystack events, then independently verify their reference."""
    secret = getattr(settings, 'PAYSTACK_SECRET_KEY', '')
    if not secret:
        return JsonResponse({'success': False, 'error': 'Webhook is not configured.'}, status=503)
    try:
        if int(request.META.get('CONTENT_LENGTH') or 0) > 65536:
            return JsonResponse({'success': False, 'error': 'Payload too large.'}, status=413)
    except ValueError:
        return JsonResponse({'success': False, 'error': 'Invalid content length.'}, status=400)
    raw_body = request.body
    signature = request.headers.get('x-paystack-signature', '')
    expected = hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha512).hexdigest()
    if len(raw_body) > 65536:
        return JsonResponse({'success': False, 'error': 'Payload too large.'}, status=413)
    if len(signature) != 128 or not hmac.compare_digest(signature, expected):
        return JsonResponse({'success': False, 'error': 'Invalid signature.'}, status=401)
    try:
        event = json.loads(raw_body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Invalid JSON.'}, status=400)
    if not isinstance(event, dict) or event.get('event') != 'charge.success':
        return JsonResponse({'success': True, 'ignored': True})
    event_data = event.get('data')
    reference = event_data.get('reference') if isinstance(event_data, dict) else None
    if not isinstance(reference, str) or not reference or len(reference) > 80:
        return JsonResponse({'success': True, 'ignored': True})
    attempt = PaymentAttempt.objects.filter(reference=reference).first()
    if attempt is None or attempt.status in {'paid', 'refund_required'}:
        return JsonResponse({'success': True, 'ignored': attempt is None})
    try:
        verified_data = _gateway_transaction(attempt.reference)
        state, _, _ = _process_verified_attempt(attempt.pk, verified_data)
    except Exception:
        logger.exception('Paystack webhook processing failed for attempt %s', attempt.pk)
        return JsonResponse({'success': False, 'error': 'Retry processing this event.'}, status=503)
    if state == 'pending':
        return JsonResponse({'success': False, 'error': 'Gateway has not confirmed this payment.'}, status=503)
    return JsonResponse({'success': True, 'state': state})


def reconcile_payment_attempts(*, limit=8, now=None):
    """Verify a bounded batch of expired or unresolved attempts through Paystack."""
    now = now or timezone.now()
    cutoff = now - timedelta(hours=24)
    retry_cutoff = now - timedelta(hours=23)
    due_open = Q(status__in=['pending', 'initialized', 'failed']) & (
        Q(expires_at__lte=now) | Q(expires_at__isnull=True, created_at__lte=cutoff)
    )
    due_review = Q(status__in=['expired', 'reconciliation_required']) & (
        Q(last_reconciled_at__isnull=True) | Q(last_reconciled_at__lte=retry_cutoff)
    )
    attempts = list(
        PaymentAttempt.objects.filter(due_open | due_review)
        .order_by('expires_at', 'created_at', 'pk')[:limit]
    )
    result = {
        'checked': 0, 'processed': 0, 'expired': 0,
        'refund_required': 0, 'reconciliation_required': 0, 'retry_later': 0,
    }
    for attempt in attempts:
        result['checked'] += 1
        try:
            if _attempt_expired(attempt, now) and attempt.status in {'pending', 'initialized', 'failed'}:
                _record_attempt_state(attempt.pk, 'expired')
            data = _gateway_transaction(attempt.reference, timeout=5)
            state, _, _ = _process_verified_attempt(attempt.pk, data)
        except Exception:
            logger.exception('Payment reconciliation failed for attempt %s', attempt.pk)
            state = _record_attempt_state(attempt.pk, 'reconciliation_required', reconciled=True)
            if state == 'reconciliation_required':
                result['reconciliation_required'] += 1
            else:
                result['retry_later'] += 1
            continue
        if state == 'paid':
            result['processed'] += 1
        elif state == 'expired':
            result['expired'] += 1
        elif state == 'refund_required':
            result['refund_required'] += 1
        elif state == 'reconciliation_required':
            result['reconciliation_required'] += 1
        else:
            result['retry_later'] += 1
    return result


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def cron_reconcile_payments(request):
    """Vercel Cron entry point; also safe for an authenticated external scheduler."""
    secret = getattr(settings, 'CRON_SECRET', '')
    if not secret:
        return JsonResponse({'error': 'CRON_SECRET is not configured'}, status=503)
    given = request.headers.get('Authorization', '')
    if not hmac.compare_digest(given.encode(), f'Bearer {secret}'.encode()):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    return JsonResponse(reconcile_payment_attempts())


def _credit_wallet_attempt(attempt_id):
    try:
        with transaction.atomic():
            attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt_id)
            if attempt.status == 'paid':
                return False
            if attempt.kind != 'wallet_topup' or attempt.status not in {
                'pending', 'initialized', 'failed', 'reconciliation_required',
            }:
                raise PurchaseValidationError('This wallet payment is not ready to process.')
            if _attempt_expired(attempt):
                attempt.status = 'refund_required'
                attempt.save(update_fields=['status', 'updated_at'])
                return False
            wallet, _ = Wallet.objects.get_or_create(user=attempt.user)
            wallet = Wallet.objects.select_for_update().get(pk=wallet.pk)
            WalletTransaction.objects.create(
                wallet=wallet,
                payment_attempt=attempt,
                transaction_type='top_up',
                amount=float(attempt.amount),
                reference=attempt.reference,
                description='Wallet top-up via Paystack',
            )
            wallet.deposit(float(attempt.amount))
            attempt.status = 'paid'
            attempt.save(update_fields=['status', 'updated_at'])
            return True
    except IntegrityError:
        if WalletTransaction.objects.filter(payment_attempt_id=attempt_id).exists():
            return False
        raise


@login_required(login_url='products:login')
def wallet_topup_verify(request):
    reference = (request.GET.get('reference') or '').strip()
    attempt = PaymentAttempt.objects.filter(
        reference=reference, user=request.user, kind='wallet_topup',
    ).first()
    if attempt is None:
        messages.error(request, 'This wallet payment is not linked to your account.')
        return redirect('products:wallet')
    if attempt.status == 'paid':
        messages.info(request, 'This wallet top-up has already been processed.')
        return redirect('products:wallet')
    try:
        data = _gateway_transaction(reference)
        state, txn, credited = _process_verified_attempt(attempt.pk, data)
    except Exception:
        logger.exception('Paystack wallet verification or processing failed for attempt %s', attempt.pk)
        messages.error(request, 'Payment verification is temporarily unavailable. Please try again shortly.')
        return redirect('products:wallet')
    if state == 'refund_required':
        messages.error(request, 'Payment was received after its payment window. Please contact support for a refund.')
    elif state == 'reconciliation_required':
        messages.error(request, 'Payment details require support review. Please do not retry yet.')
    elif state == 'paid':
        messages.success(request, 'Wallet topped up successfully.' if credited else 'This wallet top-up has already been processed.')
    elif state in {'failed', 'expired'}:
        messages.error(request, 'Wallet payment was not completed. Please start a new top-up.')
    else:
        messages.info(request, 'Payment is not yet confirmed. Please try again shortly.')
    return redirect('products:wallet')


SHOP_PAGE_SIZE = 24


def index(request):
    query = (request.GET.get('q') or request.GET.get('search') or '').strip()
    category = request.GET.get('category', '').strip()
    min_price = request.GET.get('min_price', '').strip()
    max_price = request.GET.get('max_price', '').strip()
    sort = request.GET.get('sort', 'newest').strip()

    all_products = Product.objects.all()

    category_values = {value for value, _ in Product.CATEGORY_CHOICES}
    category_values.update(
        Product.objects.exclude(category='').values_list('category', flat=True).distinct()
    )
    category_labels = dict(Product.CATEGORY_CHOICES)
    available_categories = sorted(
        ((value, category_labels.get(value, value)) for value in category_values),
        key=lambda item: item[1].lower(),
    )

    if query:
        all_products = all_products.filter(
            Q(name__icontains=query) | Q(category__icontains=query) | Q(description__icontains=query)
        )

    # Counts reflect the search but not the category filter, so the sidebar stays useful.
    category_counts = dict(
        all_products.values_list('category').annotate(total=Count('id')).values_list('category', 'total')
    )
    if category and category not in category_values:
        category = ''
    if category:
        all_products = all_products.filter(category=category)

    try:
        if min_price:
            all_products = all_products.filter(price__gte=float(min_price))
    except (TypeError, ValueError):
        min_price = ''

    try:
        if max_price:
            all_products = all_products.filter(price__lte=float(max_price))
    except (TypeError, ValueError):
        max_price = ''

    sort_options = {
        'low-high': 'price',
        'high-low': '-price',
        'newest': '-id',
        'name': 'name',
    }
    if sort not in sort_options:
        sort = 'newest'
    all_products = all_products.order_by(sort_options[sort], '-id').prefetch_related('reviews')

    paginator = Paginator(all_products, SHOP_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get('page'))

    wishlisted_ids = []
    if request.user.is_authenticated:
        wishlisted_ids = list(
            Wishlist.objects.filter(user=request.user).values_list('product_id', flat=True)
        )

    context = {
        'products': page_obj.object_list,
        'page_obj': page_obj,
        'query': query,
        'selected_category': category,
        'selected_category_label': category_labels.get(category, category),
        'min_price': min_price,
        'max_price': max_price,
        'selected_sort': sort,
        'available_categories': [
            (value, label, category_counts.get(value, 0))
            for value, label in available_categories
            if category_counts.get(value)
        ],
        'has_filters': bool(query or category or min_price or max_price),
        'wishlisted_ids': wishlisted_ids,
        'total_products': Product.objects.count(),
    }

    return render(request, 'index.html', context)


@login_required
def security_intelligence(request):
    return render(request, 'security_intelligence.html')


@login_required
@require_http_methods(['GET'])
def shodan_intelligence_api(request):
    api_key = str(getattr(settings, 'SHODAN_API_KEY', '') or '').strip()
    if not api_key:
        logger.error('Shodan integration requested without SHODAN_API_KEY configured.')
        return JsonResponse({'success': False, 'error': 'Shodan integration is not configured.'}, status=503)

    client_key = request.user.pk or request.META.get('REMOTE_ADDR', 'anonymous')
    rate_key = f'shodan-rate:{client_key}'
    if not cache.add(rate_key, True, timeout=15):
        logger.warning('Shodan rate limit triggered for client=%s', client_key)
        return JsonResponse({'success': False, 'error': 'Rate limit reached. Try again shortly.'}, status=429)

    cache_key = 'shodan-intelligence-feed:v1'
    cached_feed = cache.get(cache_key)
    if cached_feed is not None:
        return JsonResponse({'success': True, 'source': 'cache', 'items': cached_feed})

    query = str(getattr(settings, 'SHODAN_QUERY', 'ssl.cert.expired:true') or '').strip() or 'ssl.cert.expired:true'
    limit = max(1, min(getattr(settings, 'SHODAN_RESULTS_LIMIT', 10), 10))
    params = urlencode({'key': api_key, 'query': query, 'page': 1})
    request_url = f'https://api.shodan.io/shodan/host/search?{params}'

    try:
        with urllib.request.urlopen(request_url, timeout=8) as response:
            payload = json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as error:
        logger.warning(
            'Shodan API rejected request. client=%s status=%s query=%s',
            client_key,
            error.code,
            query,
        )
        status = 502 if error.code >= 500 else 400
        return JsonResponse({'success': False, 'error': 'Shodan rejected the intelligence request.'}, status=status)
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.exception(
            'Shodan API unavailable. client=%s query=%s error=%s',
            client_key,
            query,
            exc,
        )
        return JsonResponse({'success': False, 'error': 'Shodan is temporarily unavailable.'}, status=502)

    matches = payload.get('matches', []) if isinstance(payload, dict) else []
    feed = [_sanitize_shodan_match(match) for match in matches[:limit] if isinstance(match, dict)]
    cache.set(cache_key, feed, timeout=30)
    return JsonResponse({'success': True, 'source': 'live', 'items': feed})


def recent_order_activity_api(request):
    if request.method != 'GET':
        return JsonResponse({'success': False, 'error': 'Invalid method.'}, status=405)

    cutoff = timezone.now() - timedelta(hours=24)

    recent_orders = (
        Order.objects
        .filter(created_at__gte=cutoff)
        .filter(status__in=['confirmed', 'processing', 'shipped', 'delivered'])
        .select_related('shipping_address')
        .prefetch_related('items__product')
        .order_by('-created_at')
    )

    total_recent_orders = recent_orders.count()
    if total_recent_orders < 5:
        return JsonResponse({
            'success': True,
            'items': [],
            'message': 'Building up activity...'
        })

    def bucket_relative_time(created_at):
        diff = timezone.now() - created_at
        minutes = int(diff.total_seconds() // 60)

        if minutes < 10:
            return 'a few minutes ago'
        if minutes < 60:
            return 'under an hour ago'

        hours = minutes // 60
        if hours < 12:
            return 'a few hours ago'

        return 'today'

    items = []

    for order in recent_orders[:20]:
        first_item = order.items.first()
        product = first_item.product if first_item else None

        country = (order.shipping_address.country or '').strip() if order.shipping_address else ''

        items.append({
            'product': product.name if product else 'an item',
            'country': country or 'your market',
            'timestamp': bucket_relative_time(order.created_at),
        })

    return JsonResponse({
        'success': True,
        'items': items,
        'message': ''
    })


def landing_page(request):
    if request.user.is_authenticated:
        return redirect('products:product-list')

    featured_products = Product.objects.order_by('-id').prefetch_related('reviews')[:10]

    if request.method == 'POST':
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '')
        password_confirm = request.POST.get('password_confirm', '')

        if not username or len(username) < 3:
            messages.error(request, "❌ Username must be at least 3 characters.")
            return render(request, 'landing.html', {'featured_products': featured_products})
        if not email:
            messages.error(request, "❌ Email is required.")
            return render(request, 'landing.html', {'featured_products': featured_products})
        if User.objects.filter(email__iexact=email).exists():
            messages.error(request, "❌ Email already registered.")
            return render(request, 'landing.html', {'featured_products': featured_products})
        if User.objects.filter(username=username).exists():
            messages.error(request, "❌ Username already taken.")
            return render(request, 'landing.html', {'featured_products': featured_products})
        if len(password) < 8:
            messages.error(request, "❌ Password must be at least 8 characters.")
            return render(request, 'landing.html', {'featured_products': featured_products})
        if password != password_confirm:
            messages.error(request, "❌ Passwords do not match.")
            return render(request, 'landing.html', {'featured_products': featured_products})

        user = User.objects.create_user(username=username, email=email, password=password)
        user.first_name = first_name
        user.last_name = last_name
        user.save()
        referrals.record_referral(request, user)

        try:
            from .utils import send_welcome_email
            send_welcome_email(user)
        except Exception as e:
            print(f"Email error: {e}")

        messages.success(request, f"✅ Account created! Welcome, {username}. Please log in.")
        return redirect('products:login')

    now = timezone.now()
    deal_products = (
        Product.objects.filter(sale_price__isnull=False, sale_ends_at__gt=now, sale_price__lt=F('price'))
        .order_by('sale_ends_at')
        .prefetch_related('reviews')[:5]
    )
    top_rated = (
        Product.objects.annotate(avg_rating=Avg('reviews__rating'), num_reviews=Count('reviews'))
        .filter(num_reviews__gt=0)
        .order_by('-avg_rating', '-num_reviews')
        .prefetch_related('reviews')[:5]
    )
    return render(request, 'landing.html', {
        'featured_products': featured_products,
        'deal_products': deal_products,
        'top_rated': top_rated,
    })


def login_page(request):
    return login_enhanced(request)


def _get_auth_ticker_items():
    user_count = User.objects.count()
    completed_orders = Order.objects.filter(status='delivered').count()
    reviews_count = Review.objects.count()

    if user_count < 50:
        return []

    ticker_items = []

    if user_count > 0:
        ticker_items.append({
            'icon': 'bi bi-people-fill',
            'strong': f'{user_count:,}',
            'label': 'Registered users',
        })

    if completed_orders > 0:
        ticker_items.append({
            'icon': 'bi bi-cart4',
            'strong': f'{completed_orders:,}',
            'label': 'Orders completed',
        })

    if reviews_count >= 5:
        avg_rating = Review.objects.aggregate(avg_rating=Avg('rating'))['avg_rating']
        if avg_rating is not None:
            ticker_items.append({
                'icon': 'bi bi-star-fill',
                'strong': f'{avg_rating:.1f}/5',
                'label': 'Average rating',
            })

    return ticker_items


def login_enhanced(request):
    if request.user.is_authenticated:
        return redirect('products:product-list')

    ticker_items = _get_auth_ticker_items()

    if request.method == 'POST':
        username_or_email = request.POST.get('username_or_email', '').strip()
        password = request.POST.get('password', '').strip()
        user = None

        if not username_or_email or not password:
            messages.error(request, "Both email/username and password are required.")
            return render(request, 'auth/login_enhanced.html', {'auth_ticker_items': ticker_items})

        try:
            user_obj = User.objects.filter(email__iexact=username_or_email).first()
            if user_obj:
                user = authenticate(request, username=user_obj.username, password=password)
            else:
                user = authenticate(request, username=username_or_email, password=password)
        except Exception as e:
            messages.error(request, f"Login error: {str(e)}")
            return render(request, 'auth/login_enhanced.html', {'auth_ticker_items': ticker_items})

        if user is not None:
            login(request, user)
            messages.success(request, f"Welcome back, {user.first_name or user.username}!")
            next_url = request.GET.get('next')
            # Only follow same-site paths; an unchecked ?next= is an open redirect.
            if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
                return redirect(next_url)
            return redirect('products:product-list')
        else:
            messages.error(request, "Invalid email/username or password.")

    return render(request, 'auth/login_enhanced.html', {'auth_ticker_items': ticker_items})


from django.contrib.auth.views import PasswordResetView, PasswordResetConfirmView, PasswordResetDoneView
from django.urls import reverse_lazy


class CustomPasswordResetView(PasswordResetView):
    template_name = 'auth/password_reset.html'
    success_url = reverse_lazy('products:password-reset-done')
    # Unique paths: django.contrib.admin ships registration/password_reset_* templates that would
    # otherwise win (admin is earlier in INSTALLED_APPS) and link to the admin-styled /auth/reset/ page.
    email_template_name = 'auth/password_reset_email.txt'
    html_email_template_name = 'emails/password_reset.html'
    subject_template_name = 'auth/password_reset_subject.txt'
    from_email = None  # settings.DEFAULT_FROM_EMAIL (the Brevo-verified sender)
    extra_email_context = {
        'site_name': 'RedCart',
        'site_url': (settings.SITE_URL or '').rstrip('/'),
        'support_email': settings.SUPPORT_EMAIL,
    }

    def form_valid(self, form):
        from .utils import email_is_configured
        if not email_is_configured():
            logger.error('Password reset requested but no email provider is configured.')
            messages.error(self.request, "Sorry, we can't send emails right now. Please try again later or contact support.")
            return self.form_invalid(form)
        return super().form_valid(form)


class CustomPasswordResetDoneView(PasswordResetDoneView):
    template_name = 'auth/password_reset_done.html'


class CustomPasswordResetConfirmView(PasswordResetConfirmView):
    template_name = 'auth/password_reset_confirm.html'
    success_url = reverse_lazy('products:login')
    post_reset_login = True


def register_enhanced(request):
    if request.user.is_authenticated:
        return redirect('products:product-list')

    ticker_items = _get_auth_ticker_items()

    if request.method == 'POST':
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        username = request.POST.get('username', '').strip()
        email = request.POST.get('email', '').strip()
        password = request.POST.get('password', '')
        password_confirm = request.POST.get('password_confirm', '')

        if not username or len(username) < 3:
            messages.error(request, "❌ Username must be at least 3 characters.")
            return render(request, 'auth/register_enhanced.html', {'auth_ticker_items': ticker_items})
        if not email:
            messages.error(request, "❌ Email is required.")
            return render(request, 'auth/register_enhanced.html', {'auth_ticker_items': ticker_items})
        if User.objects.filter(email__iexact=email).exists():
            messages.error(request, "❌ Email already registered.")
            return render(request, 'auth/register_enhanced.html', {'auth_ticker_items': ticker_items})
        if User.objects.filter(username=username).exists():
            messages.error(request, "❌ Username already taken.")
            return render(request, 'auth/register_enhanced.html', {'auth_ticker_items': ticker_items})
        if len(password) < 8:
            messages.error(request, "❌ Password must be at least 8 characters.")
            return render(request, 'auth/register_enhanced.html', {'auth_ticker_items': ticker_items})
        if password != password_confirm:
            messages.error(request, "❌ Passwords do not match.")
            return render(request, 'auth/register_enhanced.html', {'auth_ticker_items': ticker_items})

        user = User.objects.create_user(username=username, email=email, password=password)
        user.first_name = first_name
        user.last_name = last_name
        user.save()
        referrals.record_referral(request, user)
        messages.success(request, f"✅ Account created! Welcome, {username}. Please log in.")
        return redirect('products:login')

    referrer = referrals.referrer_from_code(request.session.get(referrals.SESSION_KEY, ''))
    return render(request, 'auth/register_enhanced.html', {'auth_ticker_items': ticker_items, 'referrer': referrer})


def referral_landing(request, code):
    """Entry point for a shared referral link: remember who invited the visitor, then send them to sign up."""
    referrer = referrals.referrer_from_code(code)
    if request.user.is_authenticated:
        if referrer and referrer != request.user:
            messages.info(request, "You already have an account, so this invite link doesn't apply.")
        return redirect('products:product-list')
    if referrer is None:
        messages.warning(request, 'That invite link is not valid, but you can still create an account.')
        return redirect('products:register')
    request.session[referrals.SESSION_KEY] = code
    messages.info(request, f"{referrer.first_name or referrer.username} invited you to RedCart. Create your account to get started.")
    return redirect('products:register')


@login_required(login_url='products:login')
def referral_program(request):
    from .models import Referral

    made = Referral.objects.filter(referrer=request.user).select_related('referred_user').order_by('-created_at')
    return render(request, 'account/referrals.html', {
        'referral_link': referrals.referral_url_for(request, request.user),
        'reward_amount': referrals.reward_amount(),
        'referrals': made,
        'joined_count': made.count(),
        'rewarded_count': sum(1 for r in made if r.reward_paid),
        'earned_total': sum(1 for r in made if r.reward_paid) * referrals.reward_amount(),
    })


def logout_page(request):
    logout(request)
    messages.success(request, "👋 You have been logged out successfully.")
    return redirect('products:product-list')


@login_required(login_url='products:login')
def user_profile(request):
    user = request.user
    wallet, _ = Wallet.objects.get_or_create(user=user)
    orders = Order.objects.filter(user=user).order_by('-created_at').prefetch_related('items__product')
    loyalty_points = sum(int(order.total // 500) for order in orders if order.is_paid)
    referral_link = referrals.referral_url_for(request, user)

    return render(request, 'profile.html', {
        'user': user,
        'wallet': wallet,
        'orders': orders,
        'order_count': orders.count(),
        'loyalty_points': loyalty_points,
        'referral_link': referral_link,
    })


@login_required(login_url='products:login')
def order_track(request, order_id):
    order = get_object_or_404(Order, id=order_id, user=request.user)

    status_steps = [
        {'label': 'Order placed', 'key': 'placed', 'icon': 'bi-receipt', 'date': order.created_at,
         'detail': 'We received your order.'},
        {'label': 'Processing', 'key': 'processing', 'icon': 'bi-box-seam', 'date': None,
         'detail': 'Your items are being packed.'},
        {'label': 'Shipped', 'key': 'shipped', 'icon': 'bi-truck', 'date': order.shipped_date,
         'detail': 'On the way with our delivery partner.'},
        {'label': 'Delivered', 'key': 'delivered', 'icon': 'bi-house-check', 'date': order.delivered_date,
         'detail': 'Handed over at your address.'},
    ]
    progress_key = {
        'pending': 'placed', 'confirmed': 'placed', 'processing': 'processing',
        'shipped': 'shipped', 'delivered': 'delivered',
    }.get(order.status)
    is_stopped = order.status in {'cancelled', 'refunded'}

    step_index = next((i for i, step in enumerate(status_steps) if step['key'] == progress_key), 0)
    for index, step in enumerate(status_steps):
        step['complete'] = not is_stopped and (index < step_index or (index == step_index and progress_key == 'delivered'))
        step['active'] = not is_stopped and index == step_index and progress_key != 'delivered'

    context = {
        'order': order,
        'steps': status_steps,
        'is_stopped': is_stopped,
        'items': order.items.select_related('product').all(),
    }

    return render(request, 'order_tracking.html', context)


@login_required(login_url='products:login')
def account_dashboard(request):
    user = request.user
    wallet, _ = Wallet.objects.get_or_create(user=user)
    orders = Order.objects.filter(user=user).order_by('-created_at')
    addresses = UserAddress.objects.filter(user=user).order_by('-is_default', '-created_at')[:5]
    wishlist_items = Wishlist.objects.filter(user=user).select_related('product').order_by('-id')[:4]

    return render(request, 'account/dashboard.html', {
        'user': user,
        'wallet': wallet,
        'orders': orders,
        'addresses': addresses,
        'wishlist_items': wishlist_items,
        'order_count': orders.count(),
    })


@cart_login_required
def add_to_cart(request, item_id):
    product = get_object_or_404(Product, id=item_id)
    if product.is_out_of_stock:
        messages.error(request, f"⚠️ {product.name} is out of stock.")
        return redirect('products:product-detail', product_id=product.id)

    cart = request.session.get('cart', {})
    product_id = str(product.id)

    if product.has_active_sale:
        price = float(product.sale_price)
    else:
        price = float(product.price)

    if product_id in cart:
        if isinstance(cart[product_id], dict):
            cart[product_id]['quantity'] = cart[product_id].get('quantity', 0) + 1
        else:
            cart[product_id] = cart[product_id] + 1
    else:
        cart[product_id] = 1

    request.session['cart'] = cart
    _sync_abandoned_cart(request, cart)

    messages.success(request, f"🛒 {product.name} added to your cart! (₦{price:,.0f})")
    return _redirect_back(request, 'products:product-list')


def _get_cart_products(request, cart):
    products = []
    total = 0
    invalid_item_ids = []

    for product_id, item_data in list(cart.items()):
        try:
            product = Product.objects.get(id=int(product_id))
        except (Product.DoesNotExist, ValueError, TypeError):
            invalid_item_ids.append(product_id)
            continue

        try:
            quantity = int(item_data.get('quantity', 1) if isinstance(item_data, dict) else (item_data or 1))
        except (TypeError, ValueError, AttributeError):
            invalid_item_ids.append(product_id)
            continue
        if quantity < 1 or quantity > 10000:
            invalid_item_ids.append(product_id)
            continue

        # Prices saved in older cart entries are display hints only. Current
        # database prices are authoritative for checkout and coupon totals.
        price = product.sale_price if product.has_active_sale else product.price

        product.quantity = quantity
        product.cart_price = price
        product.total_price = price * quantity
        products.append(product)
        total += product.total_price

    if invalid_item_ids:
        for invalid_id in invalid_item_ids:
            cart.pop(invalid_id, None)
        request.session['cart'] = cart
        _sync_abandoned_cart(request, cart)
        messages.warning(request, "⚠️ Some unavailable items were removed from your cart.")

    return products, total


def _get_coupon_values(request, subtotal):
    coupon_code = request.session.get('coupon_code', '')
    coupon_discount = 0
    if coupon_code:
        coupon = Coupon.objects.filter(code__iexact=coupon_code, is_active=True).first()
        if coupon and coupon.is_valid(total=subtotal):
            coupon_discount = coupon.calculate_discount(subtotal)
        else:
            request.session.pop('coupon_code', None)
            coupon_code = ''
    return coupon_code, coupon_discount


@cart_login_required
def view_cart(request):
    cart = request.session.get('cart', {})
    products, total = _get_cart_products(request, cart)
    coupon_code, coupon_discount = _get_coupon_values(request, total)
    total_after_coupon = max(total - coupon_discount, 0)

    return render(request, 'cart.html', {
        'products': products,
        'total': total,
        'query': request.GET.get('q', ''),
        'coupon_discount': coupon_discount,
        'coupon_code': coupon_code,
        'total_after_coupon': total_after_coupon,
        'referral_link': referrals.referral_url_for(request, request.user),
        'referral_reward': referrals.reward_amount(),
    })


@cart_login_required
def delete_from_cart(request, product_id):
    cart = request.session.get('cart', {})
    product_id = str(product_id)

    if product_id in cart:
        del cart[product_id]
        request.session['cart'] = cart
        _sync_abandoned_cart(request, cart)
        messages.info(request, "🗑️ Item removed from your cart successfully.")
    else:
        messages.warning(request, "⚠️ Item not found in your cart.")

    return redirect('products:view-cart')


@require_POST
@cart_login_required
def update_cart(request):
    try:
        payload = json.loads(request.body or "{}")
        product_id = str(payload["product_id"])
        quantity = int(payload["quantity"])
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"success": False, "error": "Bad request"}, status=400)

    if not 1 <= quantity <= 99:
        return JsonResponse({"success": False, "error": "Quantity must be 1–99"}, status=400)

    cart = request.session.get("cart", {})
    if product_id not in cart:
        return JsonResponse({"success": False, "error": "Item not in cart"}, status=404)

    if isinstance(cart[product_id], dict):
        cart[product_id]["quantity"] = quantity
    else:
        cart[product_id] = quantity

    request.session["cart"] = cart
    request.session.modified = True
    _sync_abandoned_cart(request, cart)

    subtotal, discount, total = recalculate_cart(request)

    return JsonResponse({
        "success": True,
        "quantity": quantity,
        "subtotal": str(subtotal),
        "discount": str(discount),
        "total": str(total),
    })


def recalculate_cart(request):
    cart = request.session.get('cart', {})
    _, subtotal = _get_cart_products(request, cart)
    _, discount = _get_coupon_values(request, subtotal)
    subtotal = Decimal(str(subtotal))
    discount = Decimal(str(discount))
    return subtotal, discount, max(subtotal - discount, Decimal('0.00'))


@cart_login_required
def checkout(request):
    if not request.session.get('checkout_idempotency_key'):
        request.session['checkout_idempotency_key'] = uuid.uuid4().hex
    cart = request.session.get('cart', {})
    products, total = _get_cart_products(request, cart)
    coupon_code, coupon_discount = _get_coupon_values(request, total)
    total_after_coupon = max(total - coupon_discount, 0)

    insurance_threshold = 200000
    insurance_rate = 0.005
    insurance_available = total_after_coupon >= insurance_threshold
    insurance_cost = round(total_after_coupon * insurance_rate, 2) if insurance_available else 0

    wallet_balance = 0.0
    wallet_available = False
    addresses = UserAddress.objects.none()
    if request.user.is_authenticated:
        wallet, _ = Wallet.objects.get_or_create(user=request.user)
        wallet_balance = wallet.balance
        wallet_available = wallet_balance > 0
        addresses = UserAddress.objects.filter(user=request.user).order_by('-is_default', '-created_at')

    # Preselect an address just added/edited from checkout (?address=<id>), else the default.
    selected_address_id = None
    requested = request.GET.get('address', '')
    if requested.isdigit() and addresses.filter(pk=int(requested)).exists():
        selected_address_id = int(requested)
    else:
        default = next((a for a in addresses if a.is_default), None)
        selected_address_id = default.pk if default else None

    context = {
        'products': products,
        'total': total,
        'total_kobo': int(total_after_coupon * 100),
        'query': request.GET.get('q', ''),
        'paystack_public_key': getattr(settings, 'PAYSTACK_PUBLIC_KEY', ''),
        'paystack_callback_url': _get_paystack_callback_url(request),
        'coupon_code': coupon_code,
        'coupon_discount': coupon_discount,
        'total_after_coupon': total_after_coupon,
        'tax_amount': 0,
        'insurance_available': insurance_available,
        'insurance_cost': insurance_cost,
        'insurance_threshold': insurance_threshold,
        'wallet_balance': wallet_balance,
        'wallet_available': wallet_available,
        'addresses': addresses,
        'selected_address_id': selected_address_id,
        'checkout_idempotency_key': request.session['checkout_idempotency_key'],
    }

    return render(request, 'checkout.html', context)


@require_http_methods(["POST"])
@cart_login_required
def apply_coupon(request):
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except ValueError:
        payload = {}
    code = payload.get('code') or request.POST.get('code') or request.POST.get('coupon_code')
    if not code:
        return JsonResponse({'success': False, 'error': 'Coupon code is required.'}, status=400)

    code = code.strip()
    coupon = Coupon.objects.filter(code__iexact=code, is_active=True).first()

    cart = request.session.get('cart', {})
    products, total = _get_cart_products(request, cart)
    if not coupon or not coupon.is_valid(total=total):
        return JsonResponse({'success': False, 'error': 'Coupon code is not valid for your order.'}, status=400)

    request.session['coupon_code'] = coupon.code
    request.session.modified = True
    discount_amount = coupon.calculate_discount(total)
    return JsonResponse({
        'success': True,
        'message': f'Coupon "{coupon.code}" applied successfully.',
        'coupon_code': coupon.code,
        'coupon_discount': discount_amount,
        'total_after_coupon': max(total - discount_amount, 0),
    })


@require_http_methods(["POST"])
@cart_login_required
def remove_coupon(request):
    request.session.pop('coupon_code', None)
    request.session.modified = True
    return JsonResponse({'success': True, 'message': 'Coupon removed.'})


@login_required(login_url='products:login')
def reorder_order(request, order_id):
    order = get_object_or_404(Order, id=order_id, user=request.user)
    cart = request.session.get('cart', {})
    for item in order.items.all():
        product_id = str(item.product.id)
        cart[product_id] = {
            'quantity': item.quantity,
            'price': item.price,
            'name': item.product.name,
            'image': item.product.image_src,
        }
    request.session['cart'] = cart
    _sync_abandoned_cart(request, cart)
    messages.success(request, '🔄 Reorder added to your cart. You can review it before checkout.')
    return redirect('products:view-cart')


@require_http_methods(['POST'])
@login_required(login_url='products:login')
def release_escrow(request, order_id):
    order = get_object_or_404(Order, id=order_id, user=request.user)
    if order.is_paid and order.escrow_status in {'held', 'pending'}:
        order.escrow_status = 'released'
        order.escrow_release_date = timezone.now()
        order.escrow_notes = 'Buyer released funds after delivery confirmation.'
        order.save(update_fields=['escrow_status', 'escrow_release_date', 'escrow_notes', 'updated_at'])
        messages.success(request, '✅ Escrow released successfully. Funds are now available to the seller.')
    else:
        messages.info(request, 'ℹ️ Escrow is not available for release on this order yet.')
    return redirect('products:profile')


@require_http_methods(['POST'])
@login_required(login_url='products:login')
def dispute_escrow(request, order_id):
    order = get_object_or_404(Order, id=order_id, user=request.user)
    if order.is_paid and order.escrow_status in {'held', 'pending'}:
        order.escrow_status = 'disputed'
        order.escrow_notes = 'Buyer opened a dispute for this order.'
        order.save(update_fields=['escrow_status', 'escrow_notes', 'updated_at'])
        messages.warning(request, '⚠️ Escrow dispute opened. Our support team will review it shortly.')
    else:
        messages.info(request, 'ℹ️ This order is not currently protected by escrow.')
    return redirect('products:profile')


@login_required(login_url='products:login')
def order_invoice(request, order_id):
    order = get_object_or_404(Order, id=order_id, user=request.user)
    items = order.items.select_related('product').all()
    context = {
        'order': order,
        'items': items,
        'user': request.user,
        # Older orders never stored a subtotal; fall back to the line items.
        'subtotal': order.subtotal or sum(item.total_price for item in items),
        'support_email': settings.SUPPORT_EMAIL,
    }

    if request.GET.get('format') == 'pdf':
        try:
            from reportlab.pdfgen import canvas
            from reportlab.lib.pagesizes import letter
            from io import BytesIO

            buffer = BytesIO()
            pdf = canvas.Canvas(buffer, pagesize=letter)
            pdf.setTitle(f'Invoice #{order.id}')
            pdf.setFont('Helvetica-Bold', 16)
            pdf.drawString(40, 740, f'Invoice #{order.id}')
            pdf.setFont('Helvetica', 10)
            pdf.drawString(40, 720, f'Date: {order.created_at.strftime("%Y-%m-%d")}')
            pdf.drawString(40, 704, f'Customer: {request.user.get_full_name() or request.user.username}')
            pdf.drawString(40, 688, f'Email: {request.user.email}')
            y = 660
            pdf.drawString(40, y, 'Product')
            pdf.drawString(300, y, 'Qty')
            pdf.drawString(360, y, 'Unit')
            pdf.drawString(440, y, 'Total')
            y -= 18
            for item in items:
                pdf.drawString(40, y, item.product.name[:35])
                pdf.drawString(300, y, str(item.quantity))
                pdf.drawString(360, y, f'₦{item.price:.2f}')
                pdf.drawString(440, y, f'₦{item.total_price:.2f}')
                y -= 16
                if y < 80:
                    pdf.showPage()
                    y = 740
            y -= 14
            pdf.drawString(40, y, f'Subtotal: ₦{order.subtotal:.2f}')
            pdf.drawString(40, y - 14, f'Discount: ₦{order.discount:.2f}')
            pdf.drawString(40, y - 28, f'Shipping: ₦{order.shipping_cost:.2f}')
            pdf.drawString(40, y - 42, f'Total: ₦{order.total:.2f}')
            pdf.save()
            buffer.seek(0)
            pdf_response = HttpResponse(buffer, content_type='application/pdf')
            pdf_response['Content-Disposition'] = f'attachment; filename="invoice_{order.id}.pdf"'
            return pdf_response
        except ImportError:
            messages.warning(request, 'PDF generation is not available. Showing invoice as HTML instead.')

    return render(request, 'invoice.html', context)


@require_http_methods(["GET"])
def product_autocomplete(request):
    query = request.GET.get('q', '').strip()
    products = Product.objects.none()
    if query:
        products = Product.objects.filter(name__icontains=query).order_by('-id')[:10]

    return JsonResponse({
        'success': True,
        'results': [
            {
                'id': product.id,
                'name': product.name,
                'price': f'{product.sale_price if product.has_active_sale else product.price:.2f}',
                'image_src': product.image_src,
                'category': product.category,
            }
            for product in products
        ]
    })


def _derive_checkout_order_key(request, payload, channel, session_key):
    stable = {
        'session_key': session_key,
        'channel': channel,
        'address_id': str(payload.get('shipping_address_id', '')),
        'cart': request.session.get('cart', {}),
        'coupon_code': request.session.get('coupon_code', ''),
        'insurance_opted': str(payload.get('insurance_opted', '')).lower() in {'true', '1', 'yes'},
    }
    serialized = json.dumps(stable, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(serialized.encode('utf-8')).hexdigest()


def _place_internal_order(request, payload, channel, checkout_key):
    with transaction.atomic():
        existing = Order.objects.filter(user=request.user, idempotency_key=checkout_key).first()
        if existing:
            return existing, False
        purchase = _capture_purchase(
            request,
            payload.get('shipping_address_id'),
            str(payload.get('insurance_opted', '')).lower() in {'true', '1', 'yes'},
            lock_products=True,
        )
        wallet = None
        if channel == 'wallet':
            wallet, _ = Wallet.objects.get_or_create(user=request.user)
            wallet = Wallet.objects.select_for_update().get(pk=wallet.pk)
            if purchase['amount'] <= 0:
                raise PurchaseValidationError('This order total cannot be paid with Wallet.')
            try:
                wallet.withdraw(float(purchase['amount']))
            except ValueError as exc:
                raise PurchaseValidationError(str(exc)) from exc

        order = _create_order_from_purchase(
            request.user,
            purchase,
            paid=(channel == 'wallet'),
            idempotency_key=checkout_key,
        )
        if channel == 'wallet':
            WalletTransaction.objects.create(
                wallet=wallet,
                transaction_type='spend',
                amount=float(purchase['amount']),
                reference=f'WALLET-SPEND-{uuid.uuid4().hex}',
                description=f'Wallet payment for order #{order.pk}',
            )
        transaction.on_commit(lambda: send_order_confirmation_email(order))
        return order, True


@cart_login_required
def confirm_payment(request):
    if request.method != 'POST':
        return redirect('products:checkout')
    payload = _request_payload(request) if request.content_type == 'application/json' else None
    if payload is None:
        return JsonResponse({'success': False, 'error': 'Invalid checkout request.'}, status=400)

    channel = payload.get('payment_channel')
    if channel not in {'wallet', 'cod'}:
        return JsonResponse({'success': False, 'error': 'Choose Wallet or Cash on Delivery.'}, status=400)

    checkout_key = request.session.get('checkout_idempotency_key')
    submitted_key = payload.get('checkout_key')
    if not checkout_key or not isinstance(submitted_key, str) or submitted_key != checkout_key:
        return JsonResponse({'success': False, 'error': 'Checkout expired. Refresh the page and try again.'}, status=409)
    order_idempotency_key = _derive_checkout_order_key(request, payload, channel, checkout_key)

    try:
        order, created = _retry_sqlite_lock(
            lambda: _place_internal_order(request, payload, channel, order_idempotency_key)
        )
    except PurchaseValidationError as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=400)
    except IntegrityError:
        order = Order.objects.filter(user=request.user, idempotency_key=order_idempotency_key).first()
        if order is None:
            return JsonResponse({'success': False, 'error': 'Checkout could not be completed. Please retry.'}, status=409)
        created = False
    except DatabaseError:
        logger.exception('Database error completing %s order for user %s', channel, request.user.pk)
        return JsonResponse({'success': False, 'error': 'Checkout is busy. Please retry safely.'}, status=503)
    except Exception:
        logger.exception('Unexpected error completing %s order for user %s', channel, request.user.pk)
        return JsonResponse({'success': False, 'error': 'Checkout could not be completed. Please retry safely.'}, status=500)

    request.session['cart'] = {}
    request.session.pop('checkout_idempotency_key', None)
    _sync_abandoned_cart(request, {})
    return JsonResponse({
        'success': True,
        'redirect': reverse('products:order-success', args=[order.id]),
        'order_id': order.id,
        'created': created,
    })


@login_required(login_url='products:login')
def order_success(request, order_id):
    order = get_object_or_404(Order, id=order_id, user=request.user)
    if order.is_paid:
        method = order.payment_method.get_payment_type_display() if order.payment_method else ''
        payment_label = f'Paid{" by " + method if method else ""}'
    else:
        payment_label = 'Pay on delivery'
    return render(request, 'order_success.html', {
        'order': order,
        'order_total': order.total,
        'payment_label': payment_label,
        'items': order.items.select_related('product').all(),
    })


def _score_review_for_fraud(review):
    other_texts = list(
        Review.objects.exclude(pk=review.pk).values_list('review_text', flat=True)[:200]
    )
    recent_count = Review.objects.filter(
        product=review.product,
        created_at__gte=timezone.now() - timedelta(minutes=fraud_detection.BURST_WINDOW_MINUTES)
    ).count()
    score, flags, status = fraud_detection.analyze_review(
        review_text=review.review_text,
        rating=review.rating,
        is_verified_purchase=review.verified_purchase,
        user_date_joined=review.user.date_joined if review.user_id else None,
        existing_texts_to_compare=other_texts,
        recent_review_count_for_product=recent_count,
    )
    review.fraud_score = score
    review.fraud_flags = flags
    review.moderation_status = status
    review.save(update_fields=['fraud_score', 'fraud_flags', 'moderation_status'])


def _score_comment_for_fraud(comment):
    other_texts = list(
        Comment.objects.exclude(pk=comment.pk).values_list('text', flat=True)[:200]
    )
    recent_count = Comment.objects.filter(
        product=comment.product,
        created_at__gte=timezone.now() - timedelta(minutes=fraud_detection.BURST_WINDOW_MINUTES)
    ).count()
    score, flags, status = fraud_detection.analyze_review(
        review_text=comment.text,
        rating=comment.rating,
        is_verified_purchase=False,
        user_date_joined=None,
        existing_texts_to_compare=other_texts,
        recent_review_count_for_product=recent_count,
    )
    comment.fraud_score = score
    comment.fraud_flags = flags
    comment.moderation_status = status
    comment.save(update_fields=['fraud_score', 'fraud_flags', 'moderation_status'])


def _product_shopping_insights(product, reviews, price_history):
    """Create transparent, on-site shopping insights without sending customer data away."""
    current_price = product.sale_price if product.has_active_sale else product.price
    reasons = [f"Available in the {product.category} category"]
    if product.has_active_sale:
        reasons.append(f"Currently {product.discount_percentage:.0f}% off in a flash sale")
    if product.is_low_stock:
        reasons.append(f"Only {product.available_stock} unit{'s' if product.available_stock != 1 else ''} currently available")
    if product.review_count:
        reasons.append(f"Rated {product.average_review_rating:.1f}/5 from {product.review_count} customer review{'s' if product.review_count != 1 else ''}")

    outlook = None
    prices = [float(item.price) for item in price_history]
    if prices:
        historical_low = min(prices)
        previous_price = prices[-1]
        if current_price < previous_price:
            message = 'The current price is lower than the last recorded price.'
        elif current_price <= historical_low:
            message = 'This is the lowest recorded price in the available history.'
        elif current_price > previous_price:
            message = 'The price is higher than the last recorded price.'
        else:
            message = 'The price has not changed since the last recorded update.'
        outlook = {'message': message, 'historical_low': historical_low, 'current_price': current_price}

    review_summary = None
    review_list = list(reviews)
    if review_list:
        rating_counts = {rating: sum(1 for review in review_list if review.rating == rating) for rating in range(1, 6)}
        positive = sum(1 for review in review_list if review.rating >= 4)
        review_summary = {
            'total': len(review_list),
            'positive': positive,
            'average': round(sum(review.rating for review in review_list) / len(review_list), 1),
            'top_rating': max(rating_counts, key=rating_counts.get),
        }

    return {'reasons': reasons, 'outlook': outlook, 'review_summary': review_summary}


def _parse_rating(value):
    """Return a 1-5 star rating from form input, or None if it is missing or invalid."""
    try:
        rating = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return rating if 1 <= rating <= 5 else None


def _redirect_back(request, fallback):
    """Redirect to the same-site page the request came from, or to ``fallback``.

    Auth pages are skipped so a post-login "add to cart" doesn't bounce back to the login form.
    """
    referer = request.META.get('HTTP_REFERER')
    auth_paths = (reverse('products:login'), reverse('products:register'))
    if (
        referer
        and url_has_allowed_host_and_scheme(referer, allowed_hosts={request.get_host()}, require_https=request.is_secure())
        and not any(path in referer for path in auth_paths)
    ):
        return redirect(referer)
    return redirect(fallback)


def product_detail(request, product_id):
    product = get_object_or_404(Product, id=product_id)
    if request.method == 'GET':
        try:
            from .utils import track_product_view
            track_product_view(product, request.user if request.user.is_authenticated else None)
        except Exception:
            logger.exception('Could not record product view for %s', product.pk)
    product.description = (product.description or '').strip()
    failure_cache_key = f'groq_fail:{product.pk}'
    if not product.ai_description and not product.description and not cache.get(failure_cache_key):
        try:
            generated_description = generate_description(product)
            if generated_description:
                product.ai_description = generated_description
                product.save(update_fields=['ai_description'])
            else:
                cache.set(failure_cache_key, True, 600)
        except Exception:
            logger.exception('Could not generate or save description for product %s', product.pk)
            cache.set(failure_cache_key, True, 600)
    additional_images = getattr(product, 'additional_images', [])
    reviews = product.reviews.exclude(moderation_status='hidden').order_by('-created_at') if hasattr(product, 'reviews') else []
    comments = product.comments.exclude(moderation_status='hidden').order_by('-created_at') if hasattr(product, 'comments') else []

    if request.method == 'POST':
        if request.user.is_authenticated:
            rating = _parse_rating(request.POST.get('rating'))
            review_text = request.POST.get('review_text', '').strip()
            if rating is not None and review_text:
                verified_purchase = False
                completed_orders = Order.objects.filter(user=request.user, status='delivered', payment_status='paid', is_paid=True)
                if OrderItem.objects.filter(order__in=completed_orders, product=product).exists():
                    verified_purchase = True
                review_obj, _ = Review.objects.update_or_create(
                    user=request.user,
                    product=product,
                    defaults={
                        'rating': rating,
                        'review_text': review_text,
                        'verified_purchase': verified_purchase,
                    }
                )
                _score_review_for_fraud(review_obj)
                messages.success(request, "💬 Thank you for your review!")
                return redirect('products:product-detail', product_id=product.id)
            elif request.POST.get('name') and request.POST.get('text') and _parse_rating(request.POST.get('rating')) is not None:
                comment_obj = Comment.objects.create(product=product, name=request.POST.get('name'), text=request.POST.get('text'), rating=_parse_rating(request.POST.get('rating')))
                _score_comment_for_fraud(comment_obj)
                messages.success(request, "💬 Thank you for your review!")
                return redirect('products:product-detail', product_id=product.id)
            else:
                messages.error(request, "⚠️ Please provide both a rating and your review.")
        elif request.POST.get('name') and request.POST.get('text') and _parse_rating(request.POST.get('rating')) is not None:
            comment_obj = Comment.objects.create(product=product, name=request.POST.get('name'), text=request.POST.get('text'), rating=_parse_rating(request.POST.get('rating')))
            _score_comment_for_fraud(comment_obj)
            messages.success(request, "💬 Thank you for your review!")
            return redirect('products:product-detail', product_id=product.id)

    is_in_wishlist = False
    if request.user.is_authenticated:
        is_in_wishlist = Wishlist.objects.filter(user=request.user, product=product).exists()

    ai_recommendations = get_product_recommendations_ai(product, limit=4)

    price_history = product.price_history.all()[:8]
    price_history_chart = list(price_history)[::-1]
    shopping_insights = _product_shopping_insights(product, reviews, price_history_chart)
    authentication = ProductAuthentication.objects.filter(product=product, status='verified').first()

    return render(request, 'product_detail.html', {
        'product': product,
        'share_url': request.build_absolute_uri(reverse('products:product-detail', args=[product.id])),
        'comments': comments,
        'reviews': reviews,
        'additional_images': additional_images,
        'query': request.GET.get('q', ''),
        'is_in_wishlist': is_in_wishlist,
        'ai_recommendations': ai_recommendations,
        'price_history': price_history,
        'price_history_chart': price_history_chart,
        'shopping_insights': shopping_insights,
        'authentication': authentication,
    })


@login_required(login_url='products:login')
def submit_review(request, product_id):
    product = get_object_or_404(Product, id=product_id)

    if request.method == 'POST':
        rating = request.POST.get('rating', '').strip()
        review_text = request.POST.get('review_text', '').strip()

        rating = _parse_rating(rating)
        if rating is None or not review_text:
            messages.error(request, "⚠️ Please provide both a rating and your review.")
            return redirect('products:product-detail', product_id=product.id)

        completed_orders = Order.objects.filter(user=request.user, status='delivered', payment_status='paid', is_paid=True)
        verified_purchase = OrderItem.objects.filter(order__in=completed_orders, product=product).exists()

        review_obj, _ = Review.objects.update_or_create(
            user=request.user,
            product=product,
            defaults={
                'rating': rating,
                'review_text': review_text,
                'verified_purchase': verified_purchase,
            }
        )
        _score_review_for_fraud(review_obj)
        messages.success(request, "💬 Your review has been saved.")

    return redirect('products:product-detail', product_id=product.id)


@cart_login_required
def buy_now(request, product_id):
    product = get_object_or_404(Product, id=product_id)
    if product.is_out_of_stock:
        messages.error(request, f"⚠️ {product.name} is out of stock.")
        return redirect('products:product-detail', product_id=product.id)

    # Keep whatever is already in the cart; just make sure this item is in it.
    cart = request.session.get('cart', {})
    cart.setdefault(str(product.id), 1)
    request.session['cart'] = cart
    _sync_abandoned_cart(request, cart)
    messages.success(request, f"🛍️ {product.name} added for checkout!")
    return redirect('products:checkout')


CONTACT_TOPICS = [
    ('order', 'Order or delivery'),
    ('returns', 'Returns & refunds'),
    ('payment', 'Payment or wallet'),
    ('product', 'Product question'),
    ('account', 'My account'),
    ('scam', 'Report a scam'),
    ('business', 'Business & partnerships'),
    ('other', 'Something else'),
]
CONTACT_RATE_LIMIT = 5  # submissions per IP per hour


def _validate_contact_form(post):
    from django.core.validators import validate_email
    from django.core.exceptions import ValidationError

    form = {k: (post.get(k) or '').strip() for k in ('name', 'email', 'topic', 'order_number', 'subject', 'message')}
    errors = {}
    if not 2 <= len(form['name']) <= 100:
        errors['name'] = 'Please enter your name.'
    try:
        validate_email(form['email'])
    except ValidationError:
        errors['email'] = 'Please enter a valid email address so we can reply.'
    if form['topic'] not in dict(CONTACT_TOPICS):
        errors['topic'] = 'Please choose what your message is about.'
    if len(form['order_number']) > 40:
        errors['order_number'] = 'That order number looks too long.'
    if not 3 <= len(form['subject']) <= 150:
        errors['subject'] = 'Please add a short subject (3–150 characters).'
    if not 10 <= len(form['message']) <= 5000:
        errors['message'] = 'Please tell us a bit more (at least 10 characters).'
    return form, errors


def contact_us(request):
    from .models import ContactFormSubmission
    from .utils import email_is_configured

    if request.method == 'POST':
        # Honeypot: real people never see or fill the "website" field.
        if request.POST.get('website'):
            return redirect(f"{reverse('products:contact')}?sent=1")

        ip = (request.META.get('HTTP_X_FORWARDED_FOR') or request.META.get('REMOTE_ADDR') or '').split(',')[0].strip()
        rate_key = f'contact-rate:{ip}'
        if cache.get(rate_key, 0) >= CONTACT_RATE_LIMIT:
            messages.error(request, "You've sent several messages recently. Please wait a little before sending another.")
            return redirect('products:contact')

        form, errors = _validate_contact_form(request.POST)
        if errors:
            return render(request, 'contact.html', {'form': form, 'errors': errors, 'topics': CONTACT_TOPICS})

        topic_label = dict(CONTACT_TOPICS)[form['topic']]
        subject_line = f"[{topic_label}] {form['subject']}"
        if form['order_number']:
            subject_line = f"{subject_line} (Order {form['order_number']})"
        submission = ContactFormSubmission.objects.create(
            name=form['name'], email=form['email'], subject=subject_line[:255], message=form['message'],
        )
        cache.set(rate_key, cache.get(rate_key, 0) + 1, 60 * 60)

        if email_is_configured():
            context = {'submission': submission, 'topic': topic_label, 'site_url': (settings.SITE_URL or '').rstrip('/'),
                       'support_email': settings.SUPPORT_EMAIL, 'order_number': form['order_number'], 'subject': form['subject']}
            try:
                # Team notification; Reply-To lets you answer the customer straight from your inbox.
                EmailMultiAlternatives(
                    subject=f'New message: {subject_line}'[:200],
                    body=render_to_string('emails/contact_team_notification.txt', context),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    to=[settings.SUPPORT_EMAIL],
                    reply_to=[submission.email],
                ).send()
            except Exception:
                logger.exception('Contact form team notification failed for submission %s', submission.pk)
            try:
                # Customer receipt. It never repeats the message body, so the form can't be used to
                # send arbitrary content to arbitrary addresses.
                receipt = EmailMultiAlternatives(
                    subject='We received your message — RedCart',
                    body=render_to_string('emails/contact_received.txt', context),
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    to=[submission.email],
                    reply_to=[settings.SUPPORT_EMAIL],
                )
                receipt.attach_alternative(render_to_string('emails/contact_received.html', context), 'text/html')
                receipt.send()
            except Exception:
                logger.exception('Contact form receipt email failed for submission %s', submission.pk)
        else:
            logger.error('Contact form submission %s saved but no email provider is configured.', submission.pk)

        return redirect(f"{reverse('products:contact')}?sent=1")

    initial = {'topic': request.GET.get('topic', '')}
    if request.user.is_authenticated:
        initial['name'] = request.user.get_full_name() or request.user.get_username()
        initial['email'] = request.user.email
    from .models import FAQ
    return render(request, 'contact.html', {
        'form': initial,
        'errors': {},
        'topics': CONTACT_TOPICS,
        'sent': request.GET.get('sent') == '1',
        'faqs': FAQ.objects.filter(is_active=True).order_by('order')[:4],
    })


def faq(request):
    from .models import FAQ
    faqs = FAQ.objects.filter(is_active=True).order_by('order')
    categories = set(faq.category for faq in faqs)
    category = request.GET.get('category')
    if category:
        faqs = faqs.filter(category=category)
    return render(request, 'faq.html', {'faqs': faqs, 'categories': categories, 'selected_category': category})


@login_required(login_url='products:login')
def my_tickets(request):
    from .models import SupportTicket
    tickets = SupportTicket.objects.filter(user=request.user).order_by('-created_at')
    return render(request, 'support/my_tickets.html', {'tickets': tickets})


@login_required(login_url='products:login')
def create_ticket(request):
    from .models import SupportTicket

    if request.method == 'POST':
        title = request.POST.get('title', '').strip()
        description = request.POST.get('description', '').strip()
        priority = request.POST.get('priority', 'medium')
        order_id = request.POST.get('order_id')

        if title and description:
            order = None
            if order_id:
                try:
                    order = Order.objects.get(id=order_id, user=request.user)
                except Order.DoesNotExist:
                    pass
            ticket = SupportTicket.objects.create(
                user=request.user, order=order, title=title,
                description=description, priority=priority
            )
            messages.success(request, f"✅ Support ticket #{ticket.id} created successfully!")
            return redirect('products:ticket-detail', ticket_id=ticket.id)
        else:
            messages.error(request, "❌ Please fill in all required fields.")

    orders = Order.objects.filter(user=request.user)
    return render(request, 'support/create_ticket.html', {'orders': orders})


@login_required(login_url='products:login')
def ticket_detail(request, ticket_id):
    from .models import SupportTicket, TicketReply

    ticket = get_object_or_404(SupportTicket, id=ticket_id)

    if not (request.user == ticket.user or request.user.is_staff):
        messages.error(request, "❌ You don't have permission to view this ticket.")
        return redirect('products:my-tickets')

    replies = ticket.replies.all().order_by('created_at')

    if request.method == 'POST' and request.user == ticket.user:
        message = request.POST.get('message', '').strip()
        if message:
            TicketReply.objects.create(ticket=ticket, message=message, is_admin_reply=False)
            messages.success(request, "✅ Your reply has been added.")
            return redirect('products:ticket-detail', ticket_id=ticket.id)

    return render(request, 'support/ticket_detail.html', {'ticket': ticket, 'replies': replies})


@login_required(login_url='products:login')
def addresses(request):
    from .models import UserAddress
    addresses = UserAddress.objects.filter(user=request.user).order_by("-is_default", "-created_at")
    return render(request, 'account/addresses.html', {'addresses': addresses})


NIGERIAN_STATES = [
    'Abia', 'Adamawa', 'Akwa Ibom', 'Anambra', 'Bauchi', 'Bayelsa', 'Benue', 'Borno', 'Cross River',
    'Delta', 'Ebonyi', 'Edo', 'Ekiti', 'Enugu', 'FCT (Abuja)', 'Gombe', 'Imo', 'Jigawa', 'Kaduna',
    'Kano', 'Katsina', 'Kebbi', 'Kogi', 'Kwara', 'Lagos', 'Nasarawa', 'Niger', 'Ogun', 'Ondo', 'Osun',
    'Oyo', 'Plateau', 'Rivers', 'Sokoto', 'Taraba', 'Yobe', 'Zamfara',
]
ADDRESS_FIELDS = ['full_name', 'phone', 'street_address', 'landmark', 'city', 'state', 'postal_code', 'address_type']


def _validate_address_form(post):
    """Return (cleaned values, {field: error}) for the add/edit address form."""
    import re

    values = {field: (post.get(field) or '').strip() for field in ADDRESS_FIELDS}
    errors = {}
    if len(values['full_name']) < 2:
        errors['full_name'] = 'Enter the name of the person receiving the order.'
    digits = re.sub(r'[\s\-().]', '', values['phone'])
    if not re.fullmatch(r'\+?\d{10,15}', digits):
        errors['phone'] = 'Enter a valid phone number, e.g. 0803 123 4567.'
    if len(values['street_address']) < 5:
        errors['street_address'] = 'Enter your house number and street.'
    if not values['city']:
        errors['city'] = 'Enter your city or town.'
    if values['state'] not in NIGERIAN_STATES:
        errors['state'] = 'Choose your state.'
    if len(values['postal_code']) > 20:
        errors['postal_code'] = 'Postal code is too long.'
    if values['address_type'] not in dict(UserAddress.ADDRESS_TYPES):
        values['address_type'] = 'home'
    values['phone'] = digits if not errors.get('phone') else values['phone']
    return values, errors


def _save_address(user, address, values, make_default):
    """Create or update an address and keep exactly one default per user."""
    from django.db import transaction

    street = values['street_address']
    if values['landmark']:
        street = f"{street} (near {values['landmark']})"
    with transaction.atomic():
        address = address or UserAddress(user=user)
        address.full_name = values['full_name']
        address.phone = values['phone']
        address.street_address = street[:255]
        address.city = values['city']
        address.state = values['state']
        address.postal_code = values['postal_code']
        address.address_type = values['address_type']
        has_other_default = UserAddress.objects.filter(user=user, is_default=True).exclude(pk=address.pk).exists()
        address.is_default = make_default or not has_other_default
        address.save()
        if address.is_default:
            UserAddress.objects.filter(user=user, is_default=True).exclude(pk=address.pk).update(is_default=False)
    return address


def _address_redirect(request, address):
    """Go back to ?next= (e.g. checkout) with the address preselected, else to the address book."""
    next_url = request.POST.get('next') or request.GET.get('next')
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        separator = '&' if '?' in next_url else '?'
        return redirect(f'{next_url}{separator}address={address.pk}')
    return redirect('products:addresses')


def _address_form_view(request, address=None):
    next_url = request.POST.get('next') or request.GET.get('next') or ''
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        next_url = ''
    is_first = not UserAddress.objects.filter(user=request.user).exists()

    if request.method == 'POST':
        values, errors = _validate_address_form(request.POST)
        if not errors:
            saved = _save_address(request.user, address, values, request.POST.get('is_default') == 'on')
            messages.success(request, 'Address updated.' if address else 'Address saved.')
            return _address_redirect(request, saved)
        form = values
    else:
        errors = {}
        if address:
            form = {f: getattr(address, f, '') for f in ADDRESS_FIELDS if f != 'landmark'}
        else:
            name = request.user.get_full_name()
            form = {'full_name': name, 'address_type': 'home'}

    return render(request, 'account/add_address.html', {
        'address': address,
        'form': form,
        'errors': errors,
        'states': NIGERIAN_STATES,
        'next': next_url,
        'from_checkout': next_url.startswith(reverse('products:checkout')),
        'is_first': is_first,
    })


@login_required(login_url='products:login')
def add_address(request):
    return _address_form_view(request)


@login_required(login_url='products:login')
def edit_address(request, address_id):
    address = get_object_or_404(UserAddress, id=address_id, user=request.user)
    return _address_form_view(request, address)


@require_http_methods(['POST'])
@login_required(login_url='products:login')
def delete_address(request, address_id):
    address = get_object_or_404(UserAddress, id=address_id, user=request.user)
    was_default = address.is_default
    address.delete()
    if was_default:
        # Promote the most recent remaining address so checkout still has a default.
        replacement = UserAddress.objects.filter(user=request.user).order_by('-created_at').first()
        if replacement:
            replacement.is_default = True
            replacement.save(update_fields=['is_default'])
    messages.success(request, 'Address deleted.')
    return redirect('products:addresses')


@require_http_methods(['POST'])
@login_required(login_url='products:login')
def set_default_address(request, address_id):
    address = get_object_or_404(UserAddress, id=address_id, user=request.user)
    UserAddress.objects.filter(user=request.user, is_default=True).exclude(pk=address.pk).update(is_default=False)
    address.is_default = True
    address.save(update_fields=['is_default'])
    messages.success(request, 'Default address updated.')
    return redirect('products:addresses')


@login_required(login_url='products:login')
def payment_methods(request):
    from .models import PaymentMethod
    methods = PaymentMethod.objects.filter(user=request.user)
    wallet, _ = Wallet.objects.get_or_create(user=request.user)
    return render(request, 'account/payment_methods.html', {'methods': methods, 'wallet': wallet})


@login_required(login_url='products:login')
def wallet(request):
    wallet, _ = Wallet.objects.get_or_create(user=request.user)
    return render(request, 'account/wallet.html', {
        'wallet': wallet,
        'paystack_public_key': getattr(settings, 'PAYSTACK_PUBLIC_KEY', ''),
        'user_email': request.user.email,
    })


@login_required(login_url='products:login')
@require_http_methods(["GET"])
def daily_reward_status(request):
    status = login_rewards.get_reward_status(request.user)
    return JsonResponse({'success': True, **status})


@login_required(login_url='products:login')
@require_http_methods(["POST"])
def claim_daily_reward_view(request):
    result = login_rewards.claim_daily_reward(request.user)
    return JsonResponse(result)


def analytics_dashboard(request):
    if not request.user.is_staff:
        messages.error(request, "❌ You don't have permission to access this page.")
        return redirect('products:product-list')

    from .models import DailyVisitor, Order, Product, ProductView

    today = timezone.localdate()
    visits = DailyVisitor.objects

    def unique_visitors(start, end):
        return visits.filter(date__gte=start, date__lte=end).values('visitor_key').distinct().count()

    def pct_change(current, previous):
        return round((current - previous) * 100 / previous) if previous else None

    dau = visits.filter(date=today).count()
    dau_yesterday = visits.filter(date=today - timedelta(days=1)).count()
    wau = unique_visitors(today - timedelta(days=6), today)
    wau_prev = unique_visitors(today - timedelta(days=13), today - timedelta(days=7))
    mau = unique_visitors(today - timedelta(days=29), today)
    mau_prev = unique_visitors(today - timedelta(days=59), today - timedelta(days=30))
    month_start = today - timedelta(days=29)
    returning = (
        visits.filter(date__gte=month_start).values('visitor_key')
        .annotate(days=Count('date')).filter(days__gt=1).count()
    )
    signed_in_today = visits.filter(date=today, user__isnull=False).count()

    # 30-day chart: visitors and sign-ups per day.
    per_day = dict(visits.filter(date__gte=month_start).values_list('date').annotate(n=Count('id')))
    signups = dict(
        User.objects.filter(date_joined__date__gte=month_start)
        .values_list('date_joined__date').annotate(n=Count('id'))
    )
    peak = max(per_day.values(), default=0) or 1
    chart = []
    for offset in range(29, -1, -1):
        day = today - timedelta(days=offset)
        count = per_day.get(day, 0)
        chart.append({'date': day, 'visitors': count, 'signups': signups.get(day, 0), 'height': round(count * 100 / peak)})

    paid_30d = list(
        Order.objects.filter(is_paid=True, created_at__date__gte=month_start).prefetch_related('items')
    )

    return render(request, 'admin/dashboard.html', {
        'today': today,
        'dau': dau, 'dau_change': pct_change(dau, dau_yesterday), 'dau_yesterday': dau_yesterday,
        'wau': wau, 'wau_change': pct_change(wau, wau_prev),
        'mau': mau, 'mau_change': pct_change(mau, mau_prev),
        'all_time_visitors': visits.values('visitor_key').distinct().count(),
        'avg_daily': round(sum(per_day.values()) / 30, 1),
        'returning': returning,
        'returning_pct': round(returning * 100 / mau) if mau else 0,
        'signed_in_today': signed_in_today,
        'guests_today': dau - signed_in_today,
        'chart': chart,
        'users_total': User.objects.count(),
        'signups_today': signups.get(today, 0),
        'signups_7d': User.objects.filter(date_joined__date__gte=today - timedelta(days=6)).count(),
        'signups_30d': sum(signups.values()),
        'orders_today': Order.objects.filter(created_at__date=today).count(),
        'orders_30d': len(paid_30d),
        'revenue_30d': sum(order.total for order in paid_30d),  # Order.total also covers orders without a stored subtotal
        'conversion_pct': round(len(paid_30d) * 100 / mau, 1) if mau else 0,
        'total_orders': Order.objects.count(),
        'total_products': Product.objects.count(),
        'top_pages': visits.filter(date__gte=month_start).values('first_path').annotate(n=Count('id')).order_by('-n')[:6],
        'trending_products': (
            ProductView.objects.filter(viewed_at__date__gte=month_start)
            .values('product_id', 'product__name').annotate(view_count=Count('id')).order_by('-view_count')[:6]
        ),
        'newest_users': User.objects.order_by('-date_joined')[:8],
    })


def customers_dashboard(request):
    """Staff-only list of everyone who signed up, with email, how they joined and what they bought."""
    if not request.user.is_staff:
        messages.error(request, "❌ You don't have permission to access this page.")
        return redirect('products:product-list')
    from .customers import customer_queryset, customers_csv, spend_by_user

    qs = customer_queryset(request.GET)
    if request.GET.get('export') == 'csv':
        return customers_csv(qs)
    page = Paginator(qs, 50).get_page(request.GET.get('page'))
    spent = spend_by_user([u.id for u in page])
    for u in page:
        u.spent = spent.get(u.id, 0)
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'admin/customers.html', {
        'page': page,
        'total': qs.count(),
        'all_users': User.objects.count(),
        'params': params.urlencode(),
        'f': {k: request.GET.get(k, '') for k in ('q', 'period', 'method', 'newsletter', 'buyers')},
    })


def newsletter_signup(request):
    if request.method == 'POST':
        from .models import Newsletter
        from .utils import send_newsletter_confirmation_email

        email = request.POST.get('email', '').strip()
        
        if not email:
            messages.error(request, "❌ Please provide a valid email address.")
            return redirect('products:product-list')
        
        from django.core.validators import validate_email
        from django.core.exceptions import ValidationError
        from .utils import email_is_configured
        try:
            validate_email(email)
        except ValidationError:
            messages.error(request, "Please enter a valid email address.")
            return _redirect_back(request, 'products:product-list')
        if not email_is_configured():
            logger.error('Newsletter signup attempted but no email provider is configured.')
            messages.error(request, "Sorry, we can't send emails right now. Please try again later.")
            return _redirect_back(request, 'products:product-list')

        try:
            newsletter, created = Newsletter.objects.get_or_create(email=email)
            if not created and not newsletter.subscribed:
                newsletter.subscribed = True
                newsletter.save()
                created = True

            if created:
                try:
                    email_sent = send_newsletter_confirmation_email(email)
                    if email_sent:
                        messages.success(request, "✅ Successfully subscribed! Check your email for confirmation.")
                    else:
                        messages.warning(request, "⚠️ Subscribed, but could not send confirmation email right now.")
                except Exception:
                    logger.exception('Newsletter confirmation email failed for %s', email)
                    messages.warning(request, "You're subscribed, but we couldn't send the confirmation email just now.")
            else:
                try:
                    email_sent = send_newsletter_confirmation_email(email)
                    if email_sent:
                        messages.success(request, "✅ You're already subscribed. A confirmation email has been resent.")
                    else:
                        messages.warning(request, "⚠️ You're already subscribed, but we could not resend the confirmation email right now.")
                except Exception:
                    logger.exception('Newsletter confirmation resend failed for %s', email)
                    messages.warning(request, "You're already subscribed. We couldn't resend the confirmation email just now.")
        except Exception:
            logger.exception('Newsletter signup failed for %s', email)
            messages.error(request, "Something went wrong while subscribing. Please try again.")

        return _redirect_back(request, 'products:product-list')

    return redirect('products:product-list')


def newsletter_unsubscribe(request):
    from .models import Newsletter

    email = request.GET.get('email', '').strip()

    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        if email:
            newsletter = Newsletter.objects.filter(email__iexact=email).first()
            if newsletter and newsletter.subscribed:
                newsletter.subscribed = False
                newsletter.save()
                messages.success(request, "✅ Your email has been unsubscribed from the newsletter.")
            elif newsletter:
                messages.info(request, "ℹ️ This email is already unsubscribed.")
            else:
                messages.info(request, "❌ We couldn't find that email in our subscriber list.")
            return redirect('products:newsletter-unsubscribe')

    return render(request, 'newsletter_unsubscribe.html', {'email': email})


@csrf_exempt  # one-click unsubscribe from mail apps POSTs without a CSRF token
def newsletter_unsubscribe_token(request, token):
    """One-click unsubscribe link from the daily email. GET shows a confirm page; POST unsubscribes.
    (Mail apps that support List-Unsubscribe-Post send the POST directly.)"""
    from .models import Newsletter
    sub = Newsletter.objects.filter(token=token).first() if token else None
    if sub is None:
        return render(request, 'newsletter_unsubscribe.html', {'email': '', 'token_invalid': True}, status=404)
    if request.method == 'POST':
        if sub.subscribed:
            sub.subscribed = False
            sub.save(update_fields=['subscribed'])
        messages.success(request, "✅ You're unsubscribed. You won't get the daily RedCart email any more.")
        return redirect('products:product-list')
    return render(request, 'newsletter_unsubscribe.html', {'email': sub.email, 'one_click_token': token})


def cron_daily_newsletter(request):
    """Called once a day by Vercel Cron. Vercel sends `Authorization: Bearer <CRON_SECRET>`."""
    import hmac
    from .newsletter import send_daily_newsletter
    secret = getattr(settings, 'CRON_SECRET', '')
    if not secret:
        return JsonResponse({'error': 'CRON_SECRET is not configured'}, status=503)
    given = request.headers.get('Authorization', '')
    if not hmac.compare_digest(given.encode(), f'Bearer {secret}'.encode()):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    return JsonResponse(send_daily_newsletter())


# ============ EMAIL PREVIEWS ============

def preview_email_welcome(request):
    return render(request, 'emails/welcome.html', {'site_name': 'RedCart', 'username': 'John Doe'})


def preview_email_order_confirmation(request):
    sample_order = type('Order', (), {
        'id': 12345, 'created_at': timezone.now(),
        'get_status_display': 'Pending', 'total': 150.00,
    })()
    sample_item = type('OrderItem', (), {
        'product': type('Product', (), {'name': 'Sample Product'}),
        'quantity': 2, 'price': 75.00, 'total_price': 150.00,
    })()
    return render(request, 'emails/order_confirmation.html', {
        'order': sample_order, 'items': [sample_item], 'site_name': 'RedCart',
        'user': type('User', (), {'first_name': 'John', 'username': 'johndoe'}),
    })


def preview_email_order_shipped(request):
    return render(request, 'emails/order_shipped.html', {
        'order': type('Order', (), {'id': 12345, 'shipped_date': timezone.now(), 'tracking_number': 'TRK123456789'}),
        'site_name': 'RedCart',
        'user': type('User', (), {'first_name': 'John', 'username': 'johndoe'}),
    })


def preview_email_order_delivered(request):
    return render(request, 'emails/order_delivered.html', {
        'order': type('Order', (), {'id': 12345, 'delivered_date': timezone.now()}),
        'site_name': 'RedCart',
        'user': type('User', (), {'first_name': 'John', 'username': 'johndoe'}),
    })


def preview_email_contact_reply(request):
    return render(request, 'emails/contact_reply.html', {
        'name': 'John Doe', 'subject': 'Question about shipping costs',
        'reply': 'Thank you for contacting us...', 'site_name': 'RedCart',
    })


def preview_email_password_reset(request):
    return render(request, 'emails/password_reset.html', {
        'site_name': 'RedCart',
        'user': type('User', (), {'first_name': 'John', 'username': 'johndoe'}),
        'reset_link': 'http://127.0.0.1:8000/products/password-reset/',
    })


# ============ NEW PAGES ============

def blog_page(request):
    articles = [
        {'id': 1, 'title': 'Top 10 Shopping Tips for Smart Buyers', 'excerpt': 'Learn how to shop smarter and save more with these proven strategies...', 'date': '2024-04-15', 'author': 'Sarah Johnson', 'category': 'Shopping Tips', 'image_emoji': '💡', 'slug': 'top-10-shopping-tips'},
        {'id': 2, 'title': 'How to Choose the Right Product', 'excerpt': 'A comprehensive guide to selecting products that match your needs and budget...', 'date': '2024-04-10', 'author': 'Michael Smith', 'category': 'Buying Guide', 'image_emoji': '🛍️', 'slug': 'how-to-choose-product'},
        {'id': 3, 'title': 'The Benefits of Free Shipping', 'excerpt': 'Discover why free shipping saves you money and improves your shopping experience...', 'date': '2024-04-05', 'author': 'Emma Wilson', 'category': 'Promotions', 'image_emoji': '🚚', 'slug': 'benefits-free-shipping'},
        {'id': 4, 'title': 'Seasonal Sales Guide', 'excerpt': 'Plan your purchases around our biggest sales events of the year...', 'date': '2024-03-28', 'author': 'Alex Brown', 'category': 'Deals', 'image_emoji': '🎉', 'slug': 'seasonal-sales-guide'},
    ]
    return render(request, 'blog.html', {'articles': articles, 'total_articles': len(articles)})


def reviews_page(request):
    # Same visibility rule as product pages: fraud-hidden reviews are never shown.
    visible = Review.objects.exclude(moderation_status='hidden')
    stats = visible.aggregate(total=Count('id'), average=Avg('rating'))
    breakdown = {row['rating']: row['n'] for row in visible.values('rating').annotate(n=Count('id'))}
    total = stats['total'] or 0
    top_products = (
        Product.objects.annotate(
            num_reviews=Count('reviews', filter=~Q(reviews__moderation_status='hidden')),
            avg_rating=Avg('reviews__rating', filter=~Q(reviews__moderation_status='hidden')),
        )
        .filter(num_reviews__gt=0)
        .order_by('-avg_rating', '-num_reviews')
        .prefetch_related('reviews')[:5]
    )
    return render(request, 'reviews.html', {
        'recent_reviews': visible.select_related('user', 'product').order_by('-created_at')[:20],
        'total_reviews': total,
        'average_rating': stats['average'],
        'breakdown': [(star, breakdown.get(star, 0), round(breakdown.get(star, 0) * 100 / total) if total else 0) for star in range(5, 0, -1)],
        'top_products': top_products,
    })


def toggle_wishlist(request, product_id):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method.'}, status=405)
    if not request.user.is_authenticated:
        login_url = reverse('products:login') + '?next=' + reverse('products:wishlist')
        return JsonResponse({'success': False, 'login_url': login_url}, status=401)

    product = get_object_or_404(Product, id=product_id)
    wishlist_item, created = Wishlist.objects.get_or_create(user=request.user, product=product)
    if not created:
        wishlist_item.delete()
        action = 'removed'
    else:
        action = 'added'
    return JsonResponse({'success': True, 'action': action, 'product_id': product_id})


logger = logging.getLogger(__name__)


def _get_session_key(request):
    """Ensure the guest session has a stable key so their chat history persists."""
    if not request.session.session_key:
        request.session.save()
    return request.session.session_key


def _get_owned_conversation(request, conversation_id):
    """
    Fetch a ChatConversation only if the current request actually owns it —
    either the logged-in user matches, or (for guests) the session key
    matches and the conversation has no user attached. Returns None
    otherwise, so callers never leak one person's chat history to another.
    """
    try:
        conversation = ChatConversation.objects.get(id=conversation_id)
    except ChatConversation.DoesNotExist:
        return None

    if request.user.is_authenticated:
        if conversation.user_id == request.user.id:
            return conversation
        return None

    session_key = _get_session_key(request)
    if conversation.session_key == session_key and conversation.user_id is None:
        return conversation
    return None


def _derive_conversation_title(first_message):
    """Turn the first user message into a short sidebar label."""
    title = first_message.strip().replace('\n', ' ')
    return (title[:47] + '...') if len(title) > 50 else title or 'New chat'


@require_http_methods(["GET"])
def chat_conversations_list(request):
    """List the current user's (or guest session's) most recent conversations."""
    if request.user.is_authenticated:
        conversations = ChatConversation.objects.filter(user=request.user)
    else:
        session_key = _get_session_key(request)
        conversations = ChatConversation.objects.filter(session_key=session_key, user__isnull=True)

    conversations = conversations.order_by('-updated_at')[:20]

    return JsonResponse({
        'success': True,
        'conversations': [
            {'id': c.id, 'title': c.title, 'updated_at': c.updated_at.isoformat()}
            for c in conversations
        ],
    })


@require_http_methods(["GET"])
def chat_conversation_messages(request, conversation_id):
    """Fetch all messages for one conversation, if the requester owns it."""
    conversation = _get_owned_conversation(request, conversation_id)
    if conversation is None:
        return JsonResponse({'success': False, 'error': 'Conversation not found.'}, status=404)

    messages_qs = conversation.messages.order_by('created_at')
    return JsonResponse({
        'success': True,
        'conversation_id': conversation.id,
        'messages': [
            {'role': m.role, 'content': m.content}
            for m in messages_qs
        ],
    })


@require_http_methods(["POST"])
def chat_new_conversation(request):
    """Create a fresh, empty conversation — the 'New Chat' button target."""
    if request.user.is_authenticated:
        conversation = ChatConversation.objects.create(user=request.user)
    else:
        session_key = _get_session_key(request)
        conversation = ChatConversation.objects.create(session_key=session_key)

    return JsonResponse({'success': True, 'conversation_id': conversation.id})


def ai_chat(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method.'}, status=405)

    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except ValueError:
        payload = {}

    message = payload.get('message') or request.POST.get('message')
    if not message:
        return JsonResponse({'success': False, 'error': 'Message is required.'}, status=400)

    conversation_id = payload.get('conversation_id')
    conversation = None
    if conversation_id:
        conversation = _get_owned_conversation(request, conversation_id)

    if conversation is None:
        if request.user.is_authenticated:
            conversation = ChatConversation.objects.create(user=request.user)
        else:
            session_key = _get_session_key(request)
            conversation = ChatConversation.objects.create(session_key=session_key)

    ChatMessage.objects.create(conversation=conversation, role='user', content=message)

    if conversation.title == 'New chat':
        conversation.title = _derive_conversation_title(message)
        conversation.save(update_fields=['title'])

    try:
        reply = get_ai_chat_response(
            message,
            session=request.session,
            user=request.user if request.user.is_authenticated else None,
        )
        if reply:
            ChatMessage.objects.create(conversation=conversation, role='assistant', content=reply)
            conversation.save(update_fields=['updated_at'])
            return JsonResponse({
                'success': True,
                'reply': reply,
                'conversation_id': conversation.id,
            }, status=200)
        return JsonResponse({
            'success': False,
            'error': 'The AI assistant is temporarily unavailable. Please try again later.',
            'conversation_id': conversation.id,
        }, status=200)
    except Exception as exc:
        logger.exception('AI chat request failed: %s', exc)
        return JsonResponse({
            'success': False,
            'error': 'The AI assistant is temporarily unavailable. Please try again later.',
            'conversation_id': conversation.id,
        }, status=200)


def recently_viewed(request):
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method.'}, status=405)
    try:
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except ValueError:
        payload = {}

    ids = payload.get('ids', [])
    if not isinstance(ids, list):
        return JsonResponse({'success': False, 'error': 'Invalid ids list.'}, status=400)

    products = []
    seen = set()
    for raw_id in ids:
        try:
            product_id = int(raw_id)
        except (ValueError, TypeError):
            continue
        if product_id in seen:
            continue
        seen.add(product_id)
        product = Product.objects.filter(id=product_id).first()
        if product:
            display_price = product.sale_price if product.has_active_sale else product.price
            products.append({
                'id': product.id, 'name': product.name,
                'image_src': product.image_src,
                'price': f"{display_price:.2f}",
                'is_out_of_stock': product.is_out_of_stock,
            })
        if len(products) >= 6:
            break
    return JsonResponse({'success': True, 'recently_viewed': products})


@require_login_with_message
@login_required(login_url='products:login')
def wishlist_page(request):
    wishlist_items = Wishlist.objects.filter(user=request.user).select_related('product')
    message = None
    if not wishlist_items:
        message = 'Your wishlist is empty. Start adding products!'
    return render(request, 'wishlist.html', {
        'wishlist_items': wishlist_items,
        'total_wishlist': wishlist_items.count(),
        'message': message,
    })


def about_page(request):
    company_info = {
        'name': 'RedCart', 'tagline': 'Shop Smart, Live Better',
        'description': 'Your trusted online marketplace for quality products at unbeatable prices.',
        'founded': '2020', 'email': 'afolabiprosper329@gmail.com',
        'phone': '+234 (0) 801 234 5678',
        'locations': [
            {'city': 'Lagos', 'address': '123 Commercial Avenue, Victoria Island'},
            {'city': 'Abuja', 'address': '45 Business Park, Central Business District'},
        ]
    }
    stats = {
        'products': Product.objects.count(),
        'users': User.objects.count(),
        'orders': Order.objects.filter(status='delivered').count(),
        'countries': 1,
    }
    team_members = [
        {'name': 'John Afolabi', 'role': 'Founder & CEO', 'bio': 'Visionary leader with 15+ years in e-commerce', 'emoji': '👨‍💼'},
        {'name': 'Sarah Johnson', 'role': 'Head of Operations', 'bio': 'Ensuring smooth operations and customer satisfaction', 'emoji': '👩‍💼'},
        {'name': 'Michael Smith', 'role': 'Lead Developer', 'bio': 'Building the technology that powers RedCart', 'emoji': '👨‍💻'},
        {'name': 'Emma Wilson', 'role': 'Customer Success', 'bio': 'Making sure every customer gets the best experience', 'emoji': '👩‍💼'},
    ]
    return render(request, 'about.html', {'company': company_info, 'stats': stats, 'team': team_members})


# ============ LEGAL PAGES & CATEGORY PAGES ============

def privacy_policy(request):
    return render(request, 'legal/privacy_policy.html')


def terms_of_service(request):
    return render(request, 'legal/terms_of_service.html')


def cookie_policy(request):
    return render(request, 'legal/cookie_policy.html')


def buyer_protection(request):
    return render(request, 'legal/buyer_protection.html')


def stay_safe(request):
    # Contact channels come from the cart_context processor.
    return render(request, 'legal/stay_safe.html')


def category_page(request, category_slug):
    category_mapping = {
        'electronics': 'Electronics',
        'clothing': 'Clothing',
        'home-kitchen': 'Home',
        'sports': 'Sports',
        'books': 'Books',
        'toys': 'Toys',
        'accessories': 'Accessories',
        'fashion': 'Fashion',
        'fitness': 'Fitness',
        'gaming': 'Gaming',
        'home-appliances': 'Home Appliances',
        'laptops': 'Laptops',
        'phones': 'Phones',
        'sneakers': 'Sneakers',
        'watches': 'Watches',
        'beauty': 'Beauty',
    }

    category_name = category_mapping.get(category_slug.lower(), category_slug.title())
    products = Product.objects.filter(category__iexact=category_name)

    if not products.exists():
        products = Product.objects.filter(category__icontains=category_name)

    all_categories = Product.objects.values_list('category', flat=True).distinct()
    available_categories = sorted(set([c for c in all_categories if c]))

    category_labels = dict(Product.CATEGORY_CHOICES)
    page_obj = Paginator(products.order_by('-id').prefetch_related('reviews'), SHOP_PAGE_SIZE).get_page(request.GET.get('page'))
    wishlisted_ids = []
    if request.user.is_authenticated:
        wishlisted_ids = list(Wishlist.objects.filter(user=request.user).values_list('product_id', flat=True))

    context = {
        'category_name': category_labels.get(category_name, category_name),
        'category_slug': category_slug,
        'products': page_obj.object_list,
        'page_obj': page_obj,
        'product_count': page_obj.paginator.count,
        'available_categories': [(c, category_labels.get(c, c)) for c in available_categories],
        'wishlisted_ids': wishlisted_ids,
    }
    return render(request, 'products/category_page.html', context)


# ============ NOTIFICATION SYSTEM VIEWS ============

def notification_center(request):
    if not request.user.is_authenticated:
        return render(request, 'notifications/notification_center_guest.html')
    return render(request, 'notifications/notification_center.html')


@require_http_methods(["GET"])
def get_notifications(request):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Please log in'}, status=401)

    page = request.GET.get('page', 1)
    per_page = request.GET.get('per_page', 20)
    notification_type = request.GET.get('type', 'all')
    is_read = request.GET.get('is_read', None)

    notifications = Notification.objects.filter(user=request.user)

    if notification_type != 'all':
        notifications = notifications.filter(notification_type=notification_type)

    if is_read is not None:
        notifications = notifications.filter(is_read=is_read == 'true')

    paginator = Paginator(notifications, per_page)
    notifications_page = paginator.get_page(page)

    data = {
        'success': True,
        'notifications': [
            {
                'id': n.id,
                'title': n.title,
                'message': n.message,
                'type': n.notification_type,
                'is_read': n.is_read,
                'created_at': n.created_at.isoformat(),
                'read_at': n.read_at.isoformat() if n.read_at else None,
                'order_id': n.order.id if n.order else None,
                'product_id': n.product.id if n.product else None,
                'ticket_id': n.ticket.id if n.ticket else None,
            }
            for n in notifications_page
        ],
        'total': paginator.count,
        'total_pages': paginator.num_pages,
        'current_page': page,
    }
    return JsonResponse(data)


@require_http_methods(["GET"])
def get_unread_count(request):
    if not request.user.is_authenticated:
        return JsonResponse({'success': True, 'unread_count': 0})

    count = Notification.objects.filter(user=request.user, is_read=False).count()
    return JsonResponse({'success': True, 'unread_count': count})


@require_http_methods(["POST"])
def mark_notification_read(request, notification_id):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Please log in'}, status=401)

    try:
        notification = Notification.objects.get(id=notification_id, user=request.user)
        notification.mark_as_read()
        return JsonResponse({'success': True, 'message': 'Notification marked as read'})
    except Notification.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Notification not found'}, status=404)


@require_http_methods(["POST"])
def mark_all_notifications_read(request):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Please log in'}, status=401)

    updated = Notification.objects.filter(user=request.user, is_read=False).update(
        is_read=True, read_at=timezone.now()
    )
    return JsonResponse({'success': True, 'marked_count': updated})


@require_http_methods(["POST"])
def delete_notification(request, notification_id):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Please log in'}, status=401)

    try:
        notification = Notification.objects.get(id=notification_id, user=request.user)
        notification.delete()
        return JsonResponse({'success': True, 'message': 'Notification deleted'})
    except Notification.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Notification not found'}, status=404)


@require_http_methods(["POST"])
def clear_all_notifications(request):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Please log in'}, status=401)

    deleted = Notification.objects.filter(user=request.user).delete()
    return JsonResponse({'success': True, 'deleted_count': deleted[0] if deleted else 0})


@require_http_methods(["GET"])
def get_notification_settings(request):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Please log in'}, status=401)

    settings_obj, created = UserNotificationSettings.objects.get_or_create(user=request.user)
    data = {
        'success': True,
        'settings': {
            'email_order_updates': settings_obj.email_order_updates,
            'email_promotions': settings_obj.email_promotions,
            'email_newsletter': settings_obj.email_newsletter,
            'email_support_replies': settings_obj.email_support_replies,
            'push_order_updates': settings_obj.push_order_updates,
            'push_promotions': settings_obj.push_promotions,
            'push_low_stock_alerts': settings_obj.push_low_stock_alerts,
            'sound_enabled': settings_obj.sound_enabled,
            'sound_volume': settings_obj.sound_volume,
            'desktop_notifications': settings_obj.desktop_notifications,
            'dnd_enabled': settings_obj.dnd_enabled,
            'dnd_start_time': settings_obj.dnd_start_time.strftime('%H:%M') if settings_obj.dnd_start_time else None,
            'dnd_end_time': settings_obj.dnd_end_time.strftime('%H:%M') if settings_obj.dnd_end_time else None,
        }
    }
    return JsonResponse(data)


@require_http_methods(["POST"])
def update_notification_settings(request):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Please log in'}, status=401)

    try:
        data = json.loads(request.body)
        settings_obj, created = UserNotificationSettings.objects.get_or_create(user=request.user)

        for key, value in data.items():
            if hasattr(settings_obj, key):
                setattr(settings_obj, key, value)

        settings_obj.save()
        return JsonResponse({'success': True, 'message': 'Settings updated'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


def test_notification(request):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Please log in'}, status=401)

    notification = Notification.objects.create(
        user=request.user,
        title="Test Notification",
        message="Your notification system is working perfectly! 🎉",
        notification_type="success"
    )

    return JsonResponse({
        'success': True,
        'message': 'Test notification sent!',
        'notification_id': notification.id
    })


def get_vapid_public_key(request):
    return JsonResponse({
        'success': True,
        'public_key': settings.VAPID_PUBLIC_KEY if hasattr(settings, 'VAPID_PUBLIC_KEY') else ''
    })


@csrf_exempt
@require_http_methods(["POST"])
def subscribe_push_notifications(request):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Please log in'}, status=401)

    try:
        data = json.loads(request.body)
        endpoint = data.get('endpoint')
        p256dh = data.get('keys', {}).get('p256dh')
        auth = data.get('keys', {}).get('auth')

        PushNotificationSubscription.objects.update_or_create(
            endpoint=endpoint,
            defaults={
                'user': request.user,
                'p256dh': p256dh,
                'auth': auth,
                'is_active': True,
            }
        )
        return JsonResponse({'success': True})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@require_http_methods(["POST"])
def unsubscribe_push_notifications(request):
    if not request.user.is_authenticated:
        return JsonResponse({'success': False, 'error': 'Please log in'}, status=401)

    try:
        data = json.loads(request.body)
        endpoint = data.get('endpoint')

        if endpoint:
            PushNotificationSubscription.objects.filter(
                endpoint=endpoint,
                user=request.user
            ).update(is_active=False)

        return JsonResponse({'success': True, 'message': 'Unsubscribed successfully'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


def get_system_alerts(request):
    if not request.user.is_staff:
        return JsonResponse({'success': False, 'error': 'Unauthorized'}, status=403)

    alerts = SystemAlert.objects.filter(
        is_active=True
    ).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
    ).order_by('-created_at')

    data = {
        'success': True,
        'alerts': [
            {
                'id': alert.id,
                'title': alert.title,
                'message': alert.message,
                'type': alert.alert_type,
                'trigger_type': alert.trigger_type,
                'trigger_data': alert.trigger_data,
                'created_at': alert.created_at.isoformat(),
            }
            for alert in alerts
        ]
    }
    return JsonResponse(data)


@require_http_methods(["POST"])
def dismiss_system_alert(request, alert_id):
    if not request.user.is_staff:
        return JsonResponse({'success': False, 'error': 'Unauthorized'}, status=403)

    try:
        alert = SystemAlert.objects.get(id=alert_id)
        alert.is_active = False
        alert.save()
        return JsonResponse({'success': True, 'message': 'Alert dismissed'})
    except SystemAlert.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Alert not found'}, status=404)


def create_notification(user, title, message, notification_type='info', order=None, product=None, ticket=None):
    if not user or not user.is_authenticated:
        return None

    return Notification.objects.create(
        user=user,
        title=title,
        message=message,
        notification_type=notification_type,
        order=order,
        product=product,
        ticket=ticket
    )
