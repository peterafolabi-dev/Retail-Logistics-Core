import hashlib
import hmac
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, patch

import jwt
from allauth.core.exceptions import ImmediateHttpResponse
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth.models import User
from django.contrib.messages.storage.fallback import FallbackStorage
from django.db import close_old_connections
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .adapters import NoSignupFormAdapter
from .models import (
    FirebaseIdentity,
    Order,
    OrderItem,
    PaymentAttempt,
    Product,
    UserAddress,
    Wallet,
    WalletTransaction,
)
from .views import FirebaseTokenError, _verify_firebase_id_token, reconcile_payment_attempts


def paystack_response(reference, amount, *, currency='NGN', email='buyer@example.com', status='success'):
    response = Mock()
    response.json.return_value = {
        'status': True,
        'data': {
            'status': status,
            'reference': reference,
            'amount': amount,
            'currency': currency,
            'customer': {'email': email},
        },
    }
    return response


def signed_webhook(client, payload, *, signature=None):
    raw_body = json.dumps(payload, separators=(',', ':')).encode()
    signature = signature or hmac.new(b'sk_test_only', raw_body, hashlib.sha512).hexdigest()
    return client.post(
        reverse('paystack-webhook'), data=raw_body, content_type='application/json',
        HTTP_X_PAYSTACK_SIGNATURE=signature,
    )


class FinancialFixture:
    def create_purchase_fixture(self):
        self.user = User.objects.create_user('buyer', 'buyer@example.com', 'secure-test-password')
        self.product = Product.objects.create(name='Test Phone', price=1000, stock=5, image_url='https://img.test/phone.jpg')
        self.address = UserAddress.objects.create(
            user=self.user, full_name='Buyer Name', phone='08000000000',
            street_address='1 Test Road', city='Minna', state='Niger', postal_code='920001',
        )
        self.wallet = Wallet.objects.create(user=self.user, balance=5000)

    def create_checkout_attempt(self, *, quantity=2):
        return PaymentAttempt.objects.create(
            user=self.user,
            kind='checkout',
            status='initialized',
            email=self.user.email,
            amount=1000 * quantity,
            currency='NGN',
            shipping_address=self.address,
            shipping_snapshot={'full_name': 'Buyer Name', 'city': 'Minna'},
            cart_snapshot={
                'items': [{'product_id': self.product.pk, 'quantity': quantity, 'unit_price': '1000.00'}],
                'subtotal': f'{1000 * quantity:.2f}',
                'discount': '0.00',
                'insurance_cost': '0.00',
                'amount': f'{1000 * quantity:.2f}',
            },
        )


@override_settings(PAYSTACK_SECRET_KEY='sk_test_only')
class PaystackIntentTests(FinancialFixture, TestCase):
    def setUp(self):
        self.create_purchase_fixture()
        self.client.force_login(self.user)
        session = self.client.session
        session['cart'] = {str(self.product.pk): {'quantity': 2, 'price': 1}}
        session['coupon_code'] = ''
        session.save()

    def test_server_creates_bound_intent_before_initializing_paystack(self):
        def initialize(*args, **kwargs):
            attempt = PaymentAttempt.objects.get(user=self.user, kind='checkout')
            self.assertEqual(attempt.amount, 2000)
            self.assertEqual(attempt.currency, 'NGN')
            self.assertEqual(attempt.email, self.user.email)
            self.assertEqual(attempt.cart_snapshot['items'][0]['unit_price'], '1000.00')
            self.assertEqual(attempt.shipping_address_id, self.address.pk)
            response = Mock()
            response.json.return_value = {
                'status': True,
                'data': {'reference': attempt.reference, 'authorization_url': 'https://checkout.paystack.com/test'},
            }
            return response

        with patch('requests.post', side_effect=initialize) as gateway:
            response = self.client.post(
                reverse('products:paystack-initialize'),
                data=json.dumps({'shipping_address_id': self.address.pk, 'payment_channel': 'card'}),
                content_type='application/json',
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['authorization_url'], 'https://checkout.paystack.com/test')
        self.assertEqual(gateway.call_args.kwargs['json']['currency'], 'NGN')
        self.assertEqual(PaymentAttempt.objects.get(kind='checkout').status, 'initialized')

    def test_callback_creates_one_order_from_the_saved_snapshot(self):
        attempt = self.create_checkout_attempt()
        with patch('requests.get', return_value=paystack_response(attempt.reference, 200000)):
            response = self.client.get(reverse('paystack-verify'), {'reference': attempt.reference})
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get(payment_attempt=attempt)
        self.assertEqual(order.user, self.user)
        self.assertEqual(order.shipping_address_snapshot['city'], 'Minna')
        self.assertEqual(order.items.get().quantity, 2)
        self.assertEqual(order.items.get().price, 1000)
        self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 3)
        self.assertEqual(PaymentAttempt.objects.get(pk=attempt.pk).status, 'paid')

    def test_repeated_callback_is_idempotent(self):
        attempt = self.create_checkout_attempt()
        with patch('requests.get', return_value=paystack_response(attempt.reference, 200000)) as gateway:
            self.client.get(reverse('paystack-verify'), {'reference': attempt.reference})
            self.client.get(reverse('paystack-verify'), {'reference': attempt.reference})
        self.assertEqual(Order.objects.filter(payment_attempt=attempt).count(), 1)
        self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 3)
        gateway.assert_called_once()

    def test_abandoned_attempt_can_recover_when_gateway_later_confirms_success(self):
        attempt = self.create_checkout_attempt()
        with patch('requests.get', return_value=paystack_response(
            attempt.reference, 200000, status='abandoned',
        )):
            self.client.get(reverse('paystack-verify'), {'reference': attempt.reference})
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, 'failed')

        with patch('requests.get', return_value=paystack_response(attempt.reference, 200000)):
            self.client.get(reverse('paystack-verify'), {'reference': attempt.reference})
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, 'paid')
        self.assertEqual(Order.objects.filter(payment_attempt=attempt).count(), 1)

    def test_successful_checkout_webhook_without_session_creates_one_order(self):
        attempt = self.create_checkout_attempt()
        payload = {'event': 'charge.success', 'data': {'reference': attempt.reference}}
        with patch('requests.get', return_value=paystack_response(attempt.reference, 200000)) as gateway:
            first = signed_webhook(Client(), payload)
            second = signed_webhook(Client(), payload)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(Order.objects.filter(payment_attempt=attempt).count(), 1)
        self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 3)
        gateway.assert_called_once()

    def test_wrong_amount_currency_customer_or_reference_never_creates_order(self):
        cases = [
            {'amount': 199999},
            {'amount': 200000, 'currency': 'USD'},
            {'amount': 200000, 'email': 'other@example.com'},
            {'amount': 200000, 'reference': 'RC-wrong-reference'},
        ]
        for case in cases:
            with self.subTest(case=case):
                attempt = self.create_checkout_attempt()
                response_data = paystack_response(
                    case.get('reference', attempt.reference), case['amount'],
                    currency=case.get('currency', 'NGN'), email=case.get('email', self.user.email),
                )
                with patch('requests.get', return_value=response_data):
                    self.client.get(reverse('paystack-verify'), {'reference': attempt.reference})
                self.assertFalse(Order.objects.filter(payment_attempt=attempt).exists())
                self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 5)

    def test_another_customer_cannot_use_a_reference(self):
        attempt = self.create_checkout_attempt()
        other = User.objects.create_user('other', 'other@example.com', 'secure-test-password')
        client = Client()
        client.force_login(other)
        with patch('requests.get') as gateway:
            response = client.get(reverse('paystack-verify'), {'reference': attempt.reference})
        gateway.assert_not_called()
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Order.objects.exists())

    def test_stock_exhaustion_after_payment_is_marked_for_refund_without_reducing_stock(self):
        attempt = self.create_checkout_attempt()
        Product.objects.filter(pk=self.product.pk).update(stock=1)
        with patch('requests.get', return_value=paystack_response(attempt.reference, 200000)):
            self.client.get(reverse('paystack-verify'), {'reference': attempt.reference})
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, 'refund_required')
        self.assertFalse(Order.objects.filter(payment_attempt=attempt).exists())
        self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 1)

    def test_failed_order_item_creation_rolls_back_order_and_inventory(self):
        attempt = self.create_checkout_attempt()
        with patch('requests.get', return_value=paystack_response(attempt.reference, 200000)), \
             patch('products.views.OrderItem.objects.create', side_effect=RuntimeError('simulated write failure')):
            response = self.client.get(reverse('paystack-verify'), {'reference': attempt.reference})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Order.objects.filter(payment_attempt=attempt).exists())
        self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 5)
        self.assertEqual(PaymentAttempt.objects.get(pk=attempt.pk).status, 'initialized')


@override_settings(PAYSTACK_SECRET_KEY='sk_test_only')
class WalletTopupTests(FinancialFixture, TestCase):
    def setUp(self):
        self.create_purchase_fixture()
        self.client.force_login(self.user)

    def create_topup_attempt(self, *, amount=2500):
        return PaymentAttempt.objects.create(
            user=self.user, kind='wallet_topup', status='initialized',
            email=self.user.email, amount=amount, currency='NGN',
            cart_snapshot={'purpose': 'wallet_topup'},
        )

    def test_server_initializes_topup_reference_and_amount(self):
        response_payload = {'amount': 2500}

        def initialize(*args, **kwargs):
            attempt = PaymentAttempt.objects.get(user=self.user, kind='wallet_topup')
            self.assertEqual(attempt.amount, 2500)
            response = Mock()
            response.json.return_value = {
                'status': True,
                'data': {'reference': attempt.reference, 'authorization_url': 'https://checkout.paystack.com/wallet'},
            }
            return response

        with patch('requests.post', side_effect=initialize):
            response = self.client.post(
                reverse('products:wallet-topup-initialize'),
                data=json.dumps(response_payload), content_type='application/json',
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(PaymentAttempt.objects.get(kind='wallet_topup').status, 'initialized')

    def test_successful_wallet_topup_uses_shared_browser_callback_once(self):
        init_response = Mock()

        def initialize(*args, **kwargs):
            attempt = PaymentAttempt.objects.get(user=self.user, kind='wallet_topup')
            init_response.json.return_value = {
                'status': True,
                'data': {'reference': attempt.reference, 'authorization_url': 'https://checkout.paystack.com/wallet'},
            }
            self.assertTrue(kwargs['json']['callback_url'].endswith('/payments/callback/'))
            return init_response

        with patch('requests.post', side_effect=initialize):
            initialized = self.client.post(
                reverse('products:wallet-topup-initialize'),
                data=json.dumps({'amount': 2500}), content_type='application/json',
            )
        self.assertEqual(initialized.status_code, 200)
        attempt = PaymentAttempt.objects.get(kind='wallet_topup')
        with patch('requests.get', return_value=paystack_response(attempt.reference, 250000)) as gateway:
            self.client.get(reverse('paystack-callback'), {'reference': attempt.reference})
            self.client.get(reverse('paystack-callback'), {'reference': attempt.reference})
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 7500)
        self.assertEqual(WalletTransaction.objects.filter(payment_attempt=attempt).count(), 1)
        gateway.assert_called_once()

    def test_successful_wallet_topup_webhook_needs_no_session_and_is_idempotent(self):
        attempt = self.create_topup_attempt()
        anonymous = Client()
        payload = {'event': 'charge.success', 'data': {
            'reference': attempt.reference, 'status': 'failed', 'amount': 1, 'currency': 'USD',
        }}
        with patch('requests.get', return_value=paystack_response(attempt.reference, 250000)) as gateway:
            first = signed_webhook(anonymous, payload)
            second = signed_webhook(anonymous, payload)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 7500)
        self.assertEqual(WalletTransaction.objects.filter(payment_attempt=attempt).count(), 1)
        self.assertEqual(PaymentAttempt.objects.get(pk=attempt.pk).status, 'paid')
        gateway.assert_called_once()

    def test_webhook_rejects_invalid_signature_without_gateway_call(self):
        attempt = self.create_topup_attempt()
        with patch('requests.get') as gateway:
            response = signed_webhook(
                Client(), {'event': 'charge.success', 'data': {'reference': attempt.reference}},
                signature='0' * 128,
            )
        self.assertEqual(response.status_code, 401)
        gateway.assert_not_called()
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 5000)

    def test_successful_gateway_result_after_abandoned_callback_recovers_topup(self):
        attempt = self.create_topup_attempt()
        with patch('requests.get', return_value=paystack_response(
            attempt.reference, 250000, status='abandoned',
        )):
            self.client.get(reverse('products:wallet-topup-verify'), {'reference': attempt.reference})
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, 'failed')

        with patch('requests.get', return_value=paystack_response(attempt.reference, 250000)):
            self.client.get(reverse('products:wallet-topup-verify'), {'reference': attempt.reference})
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, 'paid')
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 7500)
        self.assertEqual(WalletTransaction.objects.filter(payment_attempt=attempt).count(), 1)

    def test_expired_attempt_with_captured_payment_is_refund_required(self):
        attempt = self.create_topup_attempt()
        PaymentAttempt.objects.filter(pk=attempt.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        with patch('requests.get', return_value=paystack_response(attempt.reference, 250000)):
            self.client.get(reverse('products:wallet-topup-verify'), {'reference': attempt.reference})
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, 'refund_required')
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 5000)
        self.assertFalse(WalletTransaction.objects.filter(payment_attempt=attempt).exists())

    def test_successful_gateway_with_mismatched_intent_requires_reconciliation(self):
        attempt = self.create_topup_attempt()
        payload = {'event': 'charge.success', 'data': {'reference': attempt.reference}}
        with patch('requests.get', return_value=paystack_response(attempt.reference, 250001)):
            response = signed_webhook(Client(), payload)
        self.assertEqual(response.status_code, 200)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, 'reconciliation_required')
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 5000)

    def test_wallet_topup_is_bound_and_idempotent(self):
        attempt = self.create_topup_attempt()
        with patch('requests.get', return_value=paystack_response(attempt.reference, 250000)) as gateway:
            self.client.get(reverse('products:wallet-topup-verify'), {'reference': attempt.reference})
            self.client.get(reverse('products:wallet-topup-verify'), {'reference': attempt.reference})
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 7500)
        self.assertEqual(WalletTransaction.objects.filter(payment_attempt=attempt).count(), 1)
        self.assertEqual(WalletTransaction.objects.filter(reference=attempt.reference).count(), 1)
        self.assertEqual(PaymentAttempt.objects.get(pk=attempt.pk).status, 'paid')
        gateway.assert_called_once()

    def test_wallet_topup_rejects_wrong_amount_currency_and_email(self):
        cases = [
            {'amount': 200000},
            {'amount': 250000, 'currency': 'USD'},
            {'amount': 250000, 'email': 'other@example.com'},
        ]
        for case in cases:
            with self.subTest(case=case):
                attempt = self.create_topup_attempt()
                with patch('requests.get', return_value=paystack_response(
                    attempt.reference, case['amount'], currency=case.get('currency', 'NGN'),
                    email=case.get('email', self.user.email),
                )):
                    self.client.get(reverse('products:wallet-topup-verify'), {'reference': attempt.reference})
                self.assertFalse(WalletTransaction.objects.filter(payment_attempt=attempt).exists())
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 5000)

    def test_reference_cannot_credit_a_different_wallet(self):
        attempt = self.create_topup_attempt()
        other = User.objects.create_user('other', 'other@example.com', 'secure-test-password')
        Wallet.objects.create(user=other, balance=20)
        client = Client()
        client.force_login(other)
        with patch('requests.get') as gateway:
            client.get(reverse('products:wallet-topup-verify'), {'reference': attempt.reference})
        gateway.assert_not_called()
        self.assertEqual(Wallet.objects.get(user=other).balance, 20)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 5000)


@override_settings(PAYSTACK_SECRET_KEY='sk_test_only', CRON_SECRET='cron-test-secret')
class PaymentReconciliationTests(FinancialFixture, TestCase):
    def setUp(self):
        self.create_purchase_fixture()

    def test_reconciler_marks_late_captured_payment_for_refund_without_fulfilling(self):
        attempt = self.create_checkout_attempt()
        PaymentAttempt.objects.filter(pk=attempt.pk).update(expires_at=timezone.now() - timedelta(minutes=2))
        with patch('requests.get', return_value=paystack_response(attempt.reference, 200000)):
            result = reconcile_payment_attempts()
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, 'refund_required')
        self.assertEqual(result['refund_required'], 1)
        self.assertFalse(Order.objects.filter(payment_attempt=attempt).exists())
        self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 5)

    def test_reconciliation_cron_is_authenticated_and_runs_bounded_check(self):
        url = reverse('products:cron-reconcile-payments')
        self.assertEqual(self.client.get(url).status_code, 401)
        response = self.client.get(url, HTTP_AUTHORIZATION='Bearer cron-test-secret')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['checked'], 0)


class WalletAndInventoryTests(FinancialFixture, TestCase):
    def setUp(self):
        self.create_purchase_fixture()
        self.client.force_login(self.user)

    def _checkout_post(self, channel='wallet', *, key='test-checkout-key', quantity=2):
        session = self.client.session
        session['cart'] = {str(self.product.pk): quantity}
        session['checkout_idempotency_key'] = key
        session.save()
        return self.client.post(
            reverse('products:confirm-payment'),
            data=json.dumps({
                'payment_channel': channel,
                'shipping_address_id': self.address.pk,
                'insurance_opted': False,
                'checkout_key': key,
            }),
            content_type='application/json',
        )

    def test_wallet_spend_and_order_are_created_together(self):
        response = self._checkout_post()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['success'])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 3000)
        self.assertEqual(WalletTransaction.objects.filter(transaction_type='spend').count(), 1)
        self.assertEqual(Order.objects.filter(user=self.user, is_paid=True).count(), 1)
        self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 3)

    def test_wallet_debit_rolls_back_when_order_item_creation_fails(self):
        with patch('products.views.OrderItem.objects.create', side_effect=RuntimeError('simulated write failure')):
            response = self._checkout_post()
        self.assertEqual(response.status_code, 500)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 5000)
        self.assertEqual(WalletTransaction.objects.filter(transaction_type='spend').count(), 0)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 5)

    def test_stock_exhaustion_rejects_order_without_debit(self):
        Product.objects.filter(pk=self.product.pk).update(stock=1)
        response = self._checkout_post(quantity=2)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 5000)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 1)


@override_settings(PAYSTACK_SECRET_KEY='sk_test_only')
class ConcurrentFinancialTests(FinancialFixture, TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.create_purchase_fixture()

    def _client_for(self, *, key, quantity=1):
        client = Client()
        client.force_login(self.user)
        session = client.session
        session['cart'] = {str(self.product.pk): quantity}
        session['checkout_idempotency_key'] = key
        session.save()
        return client

    def _parallel(self, requests):
        gate = Barrier(len(requests))

        def run(item):
            close_old_connections()
            client, callback = item
            try:
                gate.wait(timeout=10)
                return callback(client)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(requests)) as pool:
            return list(pool.map(run, requests))

    def test_concurrent_paystack_callbacks_create_one_order_and_decrement_once(self):
        attempt = self.create_checkout_attempt()
        clients = [self._client_for(key=f'payment-{i}') for i in range(2)]
        url = reverse('paystack-verify')
        with patch('requests.get', return_value=paystack_response(attempt.reference, 200000)):
            self._parallel([(client, lambda c: c.get(url, {'reference': attempt.reference})) for client in clients])
        self.assertEqual(Order.objects.filter(payment_attempt=attempt).count(), 1)
        self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 3)

    def test_concurrent_wallet_topup_callbacks_credit_once(self):
        attempt = PaymentAttempt.objects.create(
            user=self.user, kind='wallet_topup', status='initialized', email=self.user.email,
            amount=2500, currency='NGN', cart_snapshot={'purpose': 'wallet_topup'},
        )
        clients = [self._client_for(key=f'topup-{i}') for i in range(2)]
        url = reverse('products:wallet-topup-verify')
        with patch('requests.get', return_value=paystack_response(attempt.reference, 250000)):
            self._parallel([(client, lambda c: c.get(url, {'reference': attempt.reference})) for client in clients])
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 7500)
        self.assertEqual(WalletTransaction.objects.filter(payment_attempt=attempt).count(), 1)

    def test_concurrent_wallet_spending_cannot_make_balance_negative(self):
        self.wallet.balance = 1500
        self.wallet.save(update_fields=['balance'])
        clients = [self._client_for(key=f'spend-{i}', quantity=1) for i in range(2)]
        url = reverse('products:confirm-payment')

        def send(client):
            return client.post(url, data=json.dumps({
                'payment_channel': 'wallet', 'shipping_address_id': self.address.pk,
                'checkout_key': client.session['checkout_idempotency_key'],
            }), content_type='application/json')

        self._parallel([(client, send) for client in clients])
        self.assertGreaterEqual(Wallet.objects.get(user=self.user).balance, 0)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 500)
        self.assertEqual(Order.objects.filter(user=self.user).count(), 1)

    def test_concurrent_cod_purchases_cannot_oversell_last_unit(self):
        Product.objects.filter(pk=self.product.pk).update(stock=1)
        clients = [self._client_for(key=f'cod-{i}', quantity=1) for i in range(2)]
        url = reverse('products:confirm-payment')

        def send(client):
            return client.post(url, data=json.dumps({
                'payment_channel': 'cod', 'shipping_address_id': self.address.pk,
                'checkout_key': client.session['checkout_idempotency_key'],
            }), content_type='application/json')

        self._parallel([(client, send) for client in clients])
        self.assertEqual(Product.objects.get(pk=self.product.pk).stock, 0)
        self.assertEqual(Order.objects.filter(user=self.user).count(), 1)
        self.assertEqual(OrderItem.objects.filter(product=self.product).count(), 1)


@override_settings(FIREBASE_PROJECT_ID='redcart-test-project')
class SocialAuthenticationTests(TestCase):
    def _signed_token(self, *, email_verified=True, audience='redcart-test-project', uid='firebase-user-1'):
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
        jwk.update({'kid': 'test-signing-key', 'alg': 'RS256', 'use': 'sig'})
        now = int(time.time())
        token = jwt.encode({
            'iss': 'https://securetoken.google.com/redcart-test-project',
            'aud': audience,
            'sub': uid,
            'iat': now,
            'exp': now + 600,
            'email': 'verified@example.com',
            'email_verified': email_verified,
        }, private_key, algorithm='RS256', headers={'kid': 'test-signing-key'})
        key_response = Mock()
        key_response.json.return_value = {'keys': [jwk]}
        return token, key_response

    def test_firebase_token_requires_verified_email_and_valid_project_claims(self):
        token, key_response = self._signed_token(email_verified=False)
        with patch('requests.get', return_value=key_response):
            with self.assertRaises(FirebaseTokenError):
                _verify_firebase_id_token(token)

        token, key_response = self._signed_token(audience='attacker-project')
        with patch('requests.get', return_value=key_response):
            with self.assertRaises(FirebaseTokenError):
                _verify_firebase_id_token(token)

    @override_settings(FIREBASE_PROJECT_ID='redcart-test-project')
    def test_firebase_callback_links_only_verified_identity_and_rejects_uid_collision(self):
        user = User.objects.create_user('linked', 'verified@example.com', 'secure-test-password')
        with patch('products.views._verify_firebase_id_token', return_value={
            'uid': 'firebase-user-1', 'email': 'verified@example.com', 'name': 'Verified User',
        }):
            response = self.client.post('/auth/google/callback/', data=json.dumps({'token': 'signed'}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(FirebaseIdentity.objects.get(firebase_uid='firebase-user-1').user, user)
        self.assertEqual(int(self.client.session['_auth_user_id']), user.pk)

        conflicting_user = User.objects.create_user('other', 'other@example.com', 'secure-test-password')
        FirebaseIdentity.objects.create(user=conflicting_user, firebase_uid='different-uid', email='other@example.com')
        with patch('products.views._verify_firebase_id_token', return_value={
            'uid': 'another-firebase-uid', 'email': 'other@example.com', 'name': '',
        }):
            response = self.client.post('/auth/google/callback/', data=json.dumps({'token': 'signed'}), content_type='application/json')
        self.assertEqual(response.status_code, 409)

    def test_firebase_callback_rejects_invalid_token_without_creating_user(self):
        with patch('products.views._verify_firebase_id_token', side_effect=FirebaseTokenError('bad token')):
            response = self.client.post('/auth/google/callback/', data=json.dumps({'token': 'invalid'}), content_type='application/json')
        self.assertEqual(response.status_code, 401)
        self.assertFalse(User.objects.filter(email='verified@example.com').exists())

    def test_allauth_does_not_link_unverified_email_and_links_verified_email(self):
        from django.contrib.messages.storage.fallback import FallbackStorage
        from allauth.socialaccount.models import EmailAddress

        request = RequestFactory().get('/accounts/google/login/')
        request.session = {}
        request._messages = FallbackStorage(request)
        unverified = SimpleNamespace(
            is_existing=False,
            user=SimpleNamespace(email='existing@example.com'),
            email_addresses=[EmailAddress(email='existing@example.com', verified=False, primary=True)],
        )
        with self.assertRaises(ImmediateHttpResponse):
            NoSignupFormAdapter().pre_social_login(request, unverified)

        existing = User.objects.create_user('existing', 'existing@example.com', 'secure-test-password')
        verified = SimpleNamespace(
            is_existing=False,
            user=SimpleNamespace(email='existing@example.com'),
            email_addresses=[EmailAddress(email='existing@example.com', verified=True, primary=True)],
            connect=Mock(),
        )
        NoSignupFormAdapter().pre_social_login(request, verified)
        verified.connect.assert_called_once_with(request, existing)
