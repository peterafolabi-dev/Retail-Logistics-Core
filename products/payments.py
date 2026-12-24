"""Settling Paystack payments. The browser callback and the webhook both come through settle()."""
import logging
import secrets

from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape

from .models import (AbandonedCart, Order, OrderItem, PendingPayment, Product,
                     Wallet, WalletTransaction)
from .utils import update_stock

logger = logging.getLogger(__name__)


def _new_reference(prefix):
    return f'{prefix}-{secrets.token_hex(12)}'


def stock_problem(products):
    """A message for the first cart line asking for more than is in stock, else None."""
    for p in products:
        if int(p.quantity) > p.available_stock:
            if p.available_stock <= 0:
                return f'{p.name} is out of stock.'
            return f'Only {p.available_stock} of {p.name} left in stock.'
    return None


def place_order(user, lines, address, subtotal, discount, insurance, pay_from_wallet):
    """Wallet and cash-on-delivery orders: all of it happens, or none of it.

    Returns (order, None) or (None, error message).
    """
    with transaction.atomic():
        # Lock the products so two buyers cannot both take the last item.
        locked = {p.id: p for p in Product.objects.select_for_update()
                  .filter(id__in=[line.id for line in lines]).order_by('id')}
        for line in lines:
            if line.id not in locked:
                return None, f'{line.name} is no longer available.'
            locked[line.id].quantity = line.quantity
        problem = stock_problem(locked.values())
        if problem:
            return None, problem

        wallet = None
        total = round(subtotal - discount + insurance, 2)
        if pay_from_wallet:
            Wallet.objects.get_or_create(user=user)
            wallet = Wallet.objects.select_for_update().get(user=user)
            if wallet.balance < total:
                return None, 'Insufficient wallet balance. Please top up or choose another payment method.'

        order = Order.objects.create(
            user=user, shipping_address=address, subtotal=subtotal, discount=discount,
            insurance_opted=insurance > 0, insurance_cost=insurance,
            is_paid=pay_from_wallet,
            payment_status='paid' if pay_from_wallet else 'unpaid',
            status='confirmed' if pay_from_wallet else 'pending',
            escrow_status='held' if pay_from_wallet else 'pending',
        )
        for line in lines:
            OrderItem.objects.create(order=order, product=locked[line.id],
                                     quantity=line.quantity, price=line.cart_price)
            update_stock(locked[line.id], -int(line.quantity), reason='sale')

        if wallet:
            wallet.withdraw(total)
            WalletTransaction.objects.create(
                wallet=wallet, transaction_type='spend', amount=total,
                reference=f'WALLET-SPEND-{order.id}', description='Wallet payment for order',
            )
    return order, None


def start_order(user, cart, products, total, discount, insurance, address, session_key):
    snapshot = {str(p.id): {'quantity': int(p.quantity), 'price': float(p.cart_price)} for p in products}
    return PendingPayment.objects.create(
        reference=_new_reference('REDCART'), user=user, purpose='order',
        amount_kobo=round(total * 100), cart=snapshot, discount=discount,
        insurance_cost=insurance, shipping_address=address, session_key=session_key or '',
    )


def start_wallet_topup(user, amount):
    return PendingPayment.objects.create(
        reference=_new_reference('WALLET'), user=user, purpose='wallet',
        amount_kobo=round(amount * 100),
    )


def remaining_cart(cart, paid):
    """The cart minus what was just paid for, keeping anything added since."""
    left = {}
    for key, item in cart.items():
        quantity = int(item.get('quantity', 1) if isinstance(item, dict) else item or 1)
        quantity -= int(paid.get(key, {}).get('quantity', 0))
        if quantity > 0:
            left[key] = {**item, 'quantity': quantity} if isinstance(item, dict) else quantity
    return left


def settle(reference, data):
    """Complete a successful Paystack transaction exactly once.

    Returns 'paid', 'already', 'mismatch' or 'unknown'.
    """
    with transaction.atomic():
        pending = PendingPayment.objects.select_for_update().filter(reference=reference).first()
        if not pending:
            logger.warning('Paystack reference with no pending payment: %s', reference)
            return 'unknown'
        if pending.status == 'paid':
            return 'already'
        if data.get('amount') != pending.amount_kobo or data.get('currency', 'NGN') != 'NGN':
            pending.status = 'review'
            pending.save(update_fields=['status'])
            logger.error('Paystack amount or currency mismatch for %s', reference)
            return 'mismatch'

        if pending.purpose == 'wallet':
            _credit_wallet(pending)
        else:
            pending.order, lines = _create_order(pending)
        pending.status = 'paid'
        pending.paid_at = timezone.now()
        pending.save()

    if pending.purpose == 'order':
        _clear_saved_cart(pending)
        _send_order_emails(pending.order, pending.user, pending.amount_kobo / 100, lines)
    return 'paid'


def _credit_wallet(pending):
    Wallet.objects.get_or_create(user=pending.user)
    wallet = Wallet.objects.select_for_update().get(user=pending.user)
    amount = pending.amount_kobo / 100
    wallet.deposit(amount)
    WalletTransaction.objects.create(
        wallet=wallet, transaction_type='top_up', amount=amount,
        reference=pending.reference, description='Wallet top-up via Paystack',
    )


def _create_order(pending):
    subtotal = sum(i['price'] * i['quantity'] for i in pending.cart.values())
    order = Order.objects.create(
        user=pending.user, shipping_address=pending.shipping_address,
        subtotal=subtotal, discount=pending.discount,
        insurance_opted=pending.insurance_cost > 0, insurance_cost=pending.insurance_cost,
        is_paid=True, payment_status='paid', status='confirmed', escrow_status='held',
        notes=f'Paystack reference: {pending.reference}',
    )
    lines = []
    for product_id, item in pending.cart.items():
        product = Product.objects.select_for_update().filter(id=int(product_id)).first()
        if not product:
            order.notes += f'\nPaid for product {product_id}, which no longer exists.'
            order.save(update_fields=['notes'])
            continue
        if item['quantity'] > product.available_stock:
            order.notes += f'\nOversold: {product.name}. Check stock or refund.'
            order.save(update_fields=['notes'])
        OrderItem.objects.create(order=order, product=product, quantity=item['quantity'], price=item['price'])
        update_stock(product, -item['quantity'], reason='sale')
        lines.append((product.name, item['quantity'], item['price']))
    return order, lines


def _clear_saved_cart(pending):
    """Take paid items out of the buyer's cart, even when they never came back to the site."""
    if pending.session_key:
        session = SessionStore(session_key=pending.session_key)
        cart = session.get('cart')
        if cart:
            session['cart'] = remaining_cart(cart, pending.cart)
            session.save()
    AbandonedCart.objects.filter(user=pending.user, active=True).update(active=False)


def _send_order_emails(order, user, amount, lines):
    items_html = '<table style="width: 100%; border-collapse: collapse;"><tr style="background: #f5f5f5;"><th style="padding: 8px; text-align: left; border-bottom: 1px solid #ddd;">Product</th><th style="padding: 8px; text-align: center; border-bottom: 1px solid #ddd;">Qty</th><th style="padding: 8px; text-align: right; border-bottom: 1px solid #ddd;">Price</th></tr>'
    for name, quantity, price in lines:
        items_html += f'<tr><td style="padding: 8px; border-bottom: 1px solid #eee;">{escape(name)}</td><td style="padding: 8px; text-align: center; border-bottom: 1px solid #eee;">{quantity}</td><td style="padding: 8px; text-align: right; border-bottom: 1px solid #eee;">₦{price:,.2f}</td></tr>'
    items_html += '</table>'

    # Send order confirmation email to customer
    try:
        send_mail(
            subject=f'📦 Order Confirmation #{order.id}',
            message=f'Hi {user.first_name or user.username},\n\nThank you for your purchase! Your order #{order.id} has been confirmed.\n\nAmount: ₦{amount:,.2f}\n\nWe will notify you when your items ship.\n\nBest regards,\nRedCart Team',
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[user.email],
            html_message=f'''
            <h2>📦 Order Confirmation</h2>
            <p>Hi {user.first_name or user.username},</p>
            <p>Thank you for your purchase! Your order has been confirmed.</p>
            <p><strong>Order ID:</strong> #{order.id}</p>
            <h3>Order Details:</h3>
            {items_html}
            <p style="margin-top: 15px;"><strong>Total Amount:</strong> ₦{amount:,.2f}</p>
            <p>We will notify you when your items ship.</p>
            <hr>
            <p>If you have any questions, please reply to this email or visit our support page.</p>
            <p>Best regards,<br><strong>RedCart Team</strong></p>
            ''',
            fail_silently=False,
        )
    except Exception as e:
        print(f'Error sending order confirmation email: {str(e)}')

    # Send order notification to admin
    try:
        send_mail(
            subject=f'📦 New Order #{order.id} from {user.first_name or user.username}',
            message=f'New order received:\n\nOrder ID: {order.id}\nCustomer: {user.first_name or user.username}\nEmail: {user.email}\nAmount: ₦{amount:,.2f}',
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[settings.DEFAULT_FROM_EMAIL],
            html_message=f'''
            <h2>📦 New Order Received</h2>
            <p><strong>Order ID:</strong> #{order.id}</p>
            <p><strong>Customer:</strong> {user.first_name or user.username}</p>
            <p><strong>Email:</strong> {user.email}</p>
            <p><strong>Amount:</strong> ₦{amount:,.2f}</p>
            <h3>Items:</h3>
            {items_html}
            <p><a href="{settings.SITE_URL}/admin/products/order/{order.id}/change/">View in Admin</a></p>
            ''',
            fail_silently=False,
        )
    except Exception as e:
        print(f'Error sending order admin notification: {str(e)}')
