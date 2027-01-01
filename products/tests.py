import hashlib
import hmac
import json
from django.test import Client
from products.models import PendingPayment, Wallet
from datetime import timedelta
import json
import os
from io import StringIO
from unittest.mock import Mock, patch

import requests

from django.urls import reverse
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from . import utils
from .ai_descriptions import generate_description
from .models import Product, Comment, Order, OrderItem, Review, PriceHistory, UserAddress, Wallet


class ProductModelTests(TestCase):
    def test_str_returns_product_name(self):
        p = Product.objects.create(name='Test Product', price=10.0, stock=5, image_url='http://a.png')
        self.assertEqual(str(p), 'Test Product')

    def test_additional_images_property_honors_optional_urls(self):
        p = Product.objects.create(name='Test', price=1.0, stock=1, image_url='http://a.png', image_2='http://b.png')
        self.assertEqual(p.additional_images, ['http://b.png'])

    def test_price_history_is_recorded_when_price_changes(self):
        p = Product.objects.create(name='Pricey', price=10.0, stock=2, image_url='http://a.png')
        self.assertTrue(PriceHistory.objects.filter(product=p, price=10.0).exists())

        p.price = 12.5
        p.save()

        history = PriceHistory.objects.filter(product=p).order_by('recorded_at', 'id')
        self.assertEqual(history.count(), 2)
        self.assertEqual(history.first().price, 10.0)
        self.assertEqual(history.last().price, 12.5)


class GuestCartAccessTests(TestCase):
    def setUp(self):
        self.product = Product.objects.create(name='Widget', price=20.0, stock=10, image_url='http://a.png')

    def test_guest_is_sent_to_login_and_nothing_is_added(self):
        add_url = reverse('products:add-to-cart', args=[self.product.id])
        response = self.client.get(add_url)
        self.assertRedirects(response, f"{reverse('products:login')}?next={add_url}", fetch_redirect_response=False)
        self.assertNotIn('cart', self.client.session)

    def test_guest_cannot_open_cart_checkout_or_buy_now(self):
        for url in [
            reverse('products:view-cart'),
            reverse('products:checkout'),
            reverse('products:buy-now', args=[self.product.id]),
        ]:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response['Location'].startswith(reverse('products:login')))

    def test_guest_ajax_cart_update_gets_401_json(self):
        response = self.client.post(
            reverse('products:update-cart'), data='{}', content_type='application/json'
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['login_url'], reverse('products:login'))

    def test_login_completes_pending_add_to_cart(self):
        User.objects.create_user(username='shopper', password='pass12345')
        add_url = reverse('products:add-to-cart', args=[self.product.id])
        response = self.client.post(
            f"{reverse('products:login')}?next={add_url}",
            {'username_or_email': 'shopper', 'password': 'pass12345'},
            follow=True,
        )
        self.assertEqual(self.client.session['cart'], {str(self.product.id): 1})
        self.assertEqual(response.status_code, 200)

    def test_login_ignores_offsite_next_url(self):
        User.objects.create_user(username='shopper', password='pass12345')
        response = self.client.post(
            f"{reverse('products:login')}?next=https://evil.example.com/",
            {'username_or_email': 'shopper', 'password': 'pass12345'},
        )
        self.assertEqual(response['Location'], reverse('products:product-list'))


class CartViewTests(TestCase):
    def setUp(self):
        self.product = Product.objects.create(name='Widget', price=20.0, stock=10, image_url='http://a.png')
        User.objects.create_user(username='cart-user', password='pass')
        self.client.login(username='cart-user', password='pass')

    def test_add_to_cart_sets_session(self):
        response = self.client.post(reverse('products:add-to-cart', args=[self.product.id]), follow=True)
        self.assertEqual(self.client.session['cart'], {str(self.product.id): 1})
        self.assertEqual(response.status_code, 200)

    def test_view_cart_shows_item_and_total(self):
        session = self.client.session
        session['cart'] = {str(self.product.id): 2}
        session.save()

        response = self.client.get(reverse('products:view-cart'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Widget')
        self.assertContains(response, '40.0')

    def test_delete_from_cart_removes_item(self):
        session = self.client.session
        session['cart'] = {str(self.product.id): 2}
        session.save()

        response = self.client.post(reverse('products:delete-from-cart', args=[self.product.id]), follow=True)
        self.assertEqual(self.client.session['cart'], {})

    def test_checkout_computes_total_kobo_and_context(self):
        session = self.client.session
        session['cart'] = {str(self.product.id): 3}
        session.save()

        response = self.client.get(reverse('products:checkout'))
        self.assertEqual(response.context['total'], 60.0)
        self.assertEqual(response.context['total_kobo'], 6000)

    def test_checkout_exposes_paystack_callback_context(self):
        user = User.objects.create_user(username='checkout-user', password='pass')
        self.client.login(username='checkout-user', password='pass')

        session = self.client.session
        session['cart'] = {str(self.product.id): 1}
        session.save()

        response = self.client.get(reverse('products:checkout'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('paystack_public_key', response.context)
        self.assertIn('paystack_callback_url', response.context)
        self.assertTrue(str(response.context['paystack_callback_url']).endswith('/payments/callback/'))

    def test_checkout_renders_add_address_link_when_user_has_no_saved_addresses(self):
        user = User.objects.create_user(username='checkout-address-user', password='pass', email='address@example.com')
        self.client.login(username='checkout-address-user', password='pass')

        session = self.client.session
        session['cart'] = {str(self.product.id): 1}
        session.save()

        response = self.client.get(reverse('products:checkout'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="shipping-address"')
        self.assertContains(response, 'Add a new address')
        self.assertContains(response, reverse('products:add-address'))

    def test_test_email_route_is_removed(self):
        response = self.client.get('/products/test-email/')
        self.assertEqual(response.status_code, 404)

    def test_account_dashboard_is_available_for_authenticated_user(self):
        user = User.objects.create_user(username='account-user', password='pass', email='account@example.com')
        self.client.login(username='account-user', password='pass')

        response = self.client.get(reverse('account-dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'My account')
        self.assertContains(response, 'Wallet')
        self.assertContains(response, 'Last orders')

    def test_buy_now_sets_cart_directly(self):
        response = self.client.get(reverse('products:buy-now', args=[self.product.id]), follow=True)
        self.assertEqual(self.client.session['cart'], {str(self.product.id): 1})

    def test_confirm_payment_clears_cart(self):
        session = self.client.session
        session['cart'] = {str(self.product.id): 1}
        session.save()

        response = self.client.post(reverse('products:confirm-payment'), follow=True)
        self.assertEqual(self.client.session['cart'], {})

    def test_confirm_payment_returns_order_success_redirect_for_cod(self):
        user = User.objects.create_user(username='cod-user', password='pass', email='cod@example.com')
        self.client.login(username='cod-user', password='pass')

        address = UserAddress.objects.create(
            user=user,
            full_name='Cod User',
            phone='08000000000',
            street_address='1 Test Street',
            city='Lagos',
            state='Lagos',
            postal_code='100001'
        )

        session = self.client.session
        session['cart'] = {str(self.product.id): 1}
        session.save()

        response = self.client.post(
            reverse('products:confirm-payment'),
            data=json.dumps({
                'payment_channel': 'cod',
                'shipping_address_id': address.id,
                'insurance_opted': 'false',
                'insurance_cost': '0',
            }),
            content_type='application/json'
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertIn('/products/order-success/', data['redirect'])
        self.assertIn('order_id', data)


class ProductDetailTests(TestCase):
    def setUp(self):
        cache.clear()
        self.product = Product.objects.create(name='Gadget', price=15.0, stock=7, image_url='http://a.png')

    def test_product_detail_page_get(self):
        response = self.client.get(reverse('products:product-detail', args=[self.product.id]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Gadget')

    def test_product_detail_uses_fallback_for_blank_description(self):
        response = self.client.get(reverse('products:product-detail', args=[self.product.id]))

        self.assertContains(response, 'No description available yet.')

    def test_product_detail_generates_and_saves_ai_description_when_descriptions_are_blank(self):
        Product.objects.filter(pk=self.product.pk).update(description='')
        with patch('products.views.generate_description', return_value='A useful gadget for everyday tasks. It is listed in the Other category.') as generate:
            response = self.client.get(reverse('products:product-detail', args=[self.product.id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'A useful gadget for everyday tasks.')
        self.product.refresh_from_db()
        self.assertEqual(self.product.ai_description, 'A useful gadget for everyday tasks. It is listed in the Other category.')
        generate.assert_called_once()

    def test_product_detail_caches_generation_failures(self):
        Product.objects.filter(pk=self.product.pk).update(description='')
        with patch('products.views.generate_description', return_value=None) as generate:
            first_response = self.client.get(reverse('products:product-detail', args=[self.product.id]))
            second_response = self.client.get(reverse('products:product-detail', args=[self.product.id]))

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertContains(second_response, 'No description available yet.')
        self.assertTrue(cache.get(f'groq_fail:{self.product.pk}'))
        generate.assert_called_once()

    def test_product_detail_prefers_curated_description_over_ai_description(self):
        Product.objects.filter(pk=self.product.pk).update(
            description='Regular product description.',
            ai_description='AI product description.',
        )
        with patch('products.views.generate_description') as generate:
            response = self.client.get(reverse('products:product-detail', args=[self.product.id]))

        self.assertContains(response, 'Regular product description.')
        self.assertNotContains(response, 'AI product description.')
        generate.assert_not_called()

    def test_product_detail_does_not_generate_when_regular_description_exists(self):
        Product.objects.filter(pk=self.product.pk).update(description='Regular product description.')
        with patch('products.views.generate_description') as generate:
            response = self.client.get(reverse('products:product-detail', args=[self.product.id]))

        self.assertContains(response, 'Regular product description.')
        generate.assert_not_called()

    def test_product_detail_post_comment(self):
        response = self.client.post(reverse('products:product-detail', args=[self.product.id]), {
            'name': 'Alice',
            'text': 'Nice!',
            'rating': '4'
        }, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(Comment.objects.filter(product=self.product, name='Alice', rating=4).exists())

    def test_review_submission_marks_verified_purchase(self):
        user = User.objects.create_user(username='reviewer', password='pass')
        self.client.login(username='reviewer', password='pass')
        order = Order.objects.create(user=user, status='delivered', payment_status='paid', is_paid=True)
        OrderItem.objects.create(order=order, product=self.product, quantity=1, price=self.product.price)

        response = self.client.post(reverse('products:submit-review', args=[self.product.id]), {
            'rating': '5',
            'review_text': 'Excellent product'
        }, follow=True)

        self.assertEqual(response.status_code, 200)
        review = Review.objects.get(product=self.product, user=user)
        self.assertEqual(review.rating, 5)
        self.assertTrue(review.verified_purchase)


class ProductDescriptionGenerationTests(TestCase):
    def test_generate_description_uses_groq_timeout_and_returns_two_sentences(self):
        result = 'A practical item for everyday use. This listing is categorized under Home.'
        with patch('products.utils._get_groq_api_key', return_value='test-key'), patch(
            'products.utils._call_groq',
            return_value=result,
        ) as call_groq:
            description = generate_description(Product(
                name='Kitchen Item',
                category='Home',
                price=12.5,
            ))

        self.assertEqual(description, result)
        call_groq.assert_called_once()
        self.assertEqual(call_groq.call_args.kwargs['timeout'], 10)
        self.assertEqual(call_groq.call_args.kwargs['retries'], 1)

    def test_generate_description_rejects_invalid_sentence_count(self):
        with patch('products.utils._get_groq_api_key', return_value='test-key'), patch(
            'products.utils._call_groq',
            return_value='Only one sentence.',
        ) as call_groq:
            description = generate_description(Product(name='Kitchen Item', category='Home', price=12.5))

        self.assertIsNone(description)
        call_groq.assert_called_once()

    def test_new_empty_product_description_is_filled_by_post_save_signal(self):
        with patch('products.ai_descriptions.generate_description', return_value='A useful product. Suitable for everyday use.') as generate:
            product = Product.objects.create(
                name='New Product',
                price=10.0,
                stock=1,
                image_url='http://a.png',
                description='',
            )

        product.refresh_from_db()
        self.assertEqual(product.description, 'A useful product. Suitable for everyday use.')
        generate.assert_called_once()


class GroqClientTests(TestCase):
    def test_call_groq_uses_configured_model_and_ten_second_timeout(self):
        response = Mock()
        response.json.return_value = {
            'choices': [{'message': {'content': 'Generated response.'}}],
        }

        with patch('products.utils._get_groq_api_key', return_value='test-key'), patch(
            'products.utils.settings.GROQ_MODEL', 'openai/gpt-oss-120b',
        ), patch('products.utils.requests.post', return_value=response) as post:
            result = utils._call_groq(prompt='Test prompt')

        self.assertEqual(result, 'Generated response.')
        self.assertEqual(post.call_args.kwargs['json']['model'], 'openai/gpt-oss-120b')
        self.assertEqual(post.call_args.kwargs['timeout'], 10)

    def test_call_groq_does_not_call_api_without_model(self):
        with patch('products.utils._get_groq_api_key', return_value='test-key'), patch(
            'products.utils.settings.GROQ_MODEL', '',
        ), patch('products.utils.requests.post') as post:
            result = utils._call_groq(prompt='Test prompt')

        self.assertIsNone(result)
        post.assert_not_called()

    def test_call_groq_handles_request_exception_without_retrying(self):
        with patch('products.utils._get_groq_api_key', return_value='test-key'), patch(
            'products.utils.settings.GROQ_MODEL', 'openai/gpt-oss-120b',
        ), patch(
            'products.utils.requests.post',
            side_effect=utils.requests.exceptions.ConnectionError('unavailable'),
        ) as post:
            result = utils._call_groq(prompt='Test prompt', retries=5)

        self.assertIsNone(result)
        post.assert_called_once()


class EnsureSuperuserCommandTests(TestCase):
    def test_missing_environment_values_warn_and_exit_cleanly(self):
        output = StringIO()
        with patch.dict(os.environ, {
            'DJANGO_SUPERUSER_USERNAME': '',
            'DJANGO_SUPERUSER_EMAIL': '',
            'DJANGO_SUPERUSER_PASSWORD': '',
        }):
            call_command('ensure_superuser', stdout=output)

        self.assertIn('Skipping superuser setup', output.getvalue())

    def test_command_creates_then_repairs_superuser_without_printing_password(self):
        environment = {
            'DJANGO_SUPERUSER_USERNAME': 'deploy-admin',
            'DJANGO_SUPERUSER_EMAIL': 'deploy-admin@example.com',
            'DJANGO_SUPERUSER_PASSWORD': 'Test-Only-Password-123!',
        }
        output = StringIO()
        with patch.dict(os.environ, environment):
            call_command('ensure_superuser', stdout=output)
            user = User.objects.get(username='deploy-admin')
            user.is_staff = False
            user.is_superuser = False
            user.is_active = False
            user.set_password('old-password')
            user.save()
            call_command('ensure_superuser', stdout=output)

        user.refresh_from_db()
        self.assertTrue(user.check_password(environment['DJANGO_SUPERUSER_PASSWORD']))
        self.assertTrue(user.is_staff)
        self.assertTrue(user.is_superuser)
        self.assertTrue(user.is_active)
        self.assertEqual(User.objects.filter(username='deploy-admin').count(), 1)
        self.assertNotIn(environment['DJANGO_SUPERUSER_PASSWORD'], output.getvalue())


class ShopFilterTests(TestCase):
    def setUp(self):
        self.alpha = Product.objects.create(name='Alpha Phone', price=100.0, stock=5, category='Electronics', image_url='http://a.png')
        self.beta = Product.objects.create(name='Beta Phone', price=300.0, stock=5, category='Electronics', image_url='http://b.png')
        self.camera = Product.objects.create(name='Alpha Camera', price=200.0, stock=5, category='Accessories', image_url='http://c.png')

    def test_filters_combine_with_search_and_preserve_query_values(self):
        response = self.client.get(reverse('products:product-list'), {
            'search': 'Alpha',
            'category': 'Electronics',
            'min_price': '50',
            'max_price': '150',
            'sort': 'low-high',
        })

        products = response.context['products']
        self.assertEqual([product.id for product in products], [self.alpha.id])
        self.assertEqual(response.context['query'], 'Alpha')
        self.assertEqual(response.context['selected_category'], 'Electronics')
        self.assertEqual(response.context['min_price'], '50')
        self.assertEqual(response.context['max_price'], '150')
        self.assertEqual(response.context['selected_sort'], 'low-high')

    def test_supported_sort_modes_order_results(self):
        expected_orders = {
            'low-high': [self.alpha.id, self.camera.id, self.beta.id],
            'high-low': [self.beta.id, self.camera.id, self.alpha.id],
            'newest': [self.camera.id, self.beta.id, self.alpha.id],
            'name': [self.camera.id, self.alpha.id, self.beta.id],
        }

        for sort, expected_ids in expected_orders.items():
            with self.subTest(sort=sort):
                response = self.client.get(reverse('products:product-list'), {'sort': sort})
                self.assertEqual([product.id for product in response.context['products']], expected_ids)

    def test_search_matches_description_and_paginates(self):
        Product.objects.filter(pk=self.camera.pk).update(description='Mirrorless body with a zoom lens.')
        response = self.client.get(reverse('products:product-list'), {'search': 'mirrorless'})
        self.assertEqual([product.id for product in response.context['products']], [self.camera.id])

        for index in range(30):
            Product.objects.create(name=f'Bulk {index}', price=10.0, stock=1, category='Other', image_url='http://x.png')
        first = self.client.get(reverse('products:product-list'))
        second = self.client.get(reverse('products:product-list'), {'page': 2})
        self.assertEqual(len(first.context['products']), 24)
        self.assertEqual(len(second.context['products']), 9)
        self.assertContains(second, 'Page 2 of 2')

    def test_unknown_category_is_ignored(self):
        response = self.client.get(reverse('products:product-list'), {'category': 'Nope'})
        self.assertEqual(response.context['selected_category'], '')
        self.assertEqual(len(response.context['products']), 3)


class OrderTrackingTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='tracker', password='pass')
        self.client.login(username='tracker', password='pass')
        self.order = Order.objects.create(user=self.user, status='processing', tracking_number='TRK123')

    def test_order_tracking_page_renders_status_steps(self):
        response = self.client.get(reverse('products:order-track', args=[self.order.id]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Placed')
        self.assertContains(response, 'Processing')
        self.assertContains(response, 'Shipped')
        self.assertContains(response, 'Delivered')
        self.assertContains(response, 'TRK123')


class OrderModelTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='john', password='pass')
        self.product = Product.objects.create(name='Item', price=10.0, stock=5, image_url='http://a.png')
        self.order = Order.objects.create(user=self.user)

    def test_order_total_and_orderitem_total_price(self):
        OrderItem.objects.create(order=self.order, product=self.product, quantity=3, price=10.0)
        self.assertEqual(self.order.total, 30.0)
        item = self.order.items.first()
        self.assertEqual(item.total_price, 30.0)

    def test_release_escrow_updates_status(self):
        self.order.is_paid = True
        self.order.escrow_status = 'held'
        self.order.save()

        response = self.client.login(username='john', password='pass')
        self.assertTrue(response)

        response = self.client.post(reverse('products:release-escrow', args=[self.order.id]))
        self.assertEqual(response.status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual(self.order.escrow_status, 'released')
        self.assertTrue(self.order.escrow_release_date is not None)

    def test_escrow_helpers_reflect_paid_protected_orders(self):
        self.order.is_paid = True
        self.order.escrow_status = 'held'
        self.order.save()

        self.assertTrue(self.order.escrow_is_protected)
        self.assertEqual(self.order.escrow_badge, 'Protected')

    def test_delivered_orders_release_escrow_automatically(self):
        self.order.is_paid = True
        self.order.escrow_status = 'held'
        self.order.status = 'delivered'
        self.order.delivered_date = timezone.now()
        self.order.save()

        self.order.refresh_from_db()
        self.assertEqual(self.order.escrow_status, 'released')
        self.assertIsNotNone(self.order.escrow_release_date)


class ReferralProgramTests(TestCase):
    def setUp(self):
        from . import referrals
        self.referrals = referrals
        self.referrer = User.objects.create_user(username='ada', password='pass12345', first_name='Ada')

    def _signup_via_link(self, username='friend'):
        code = self.referrals.referral_code_for(self.referrer)
        landing = self.client.get(reverse('products:referral', args=[code]))
        self.assertRedirects(landing, reverse('products:register'), fetch_redirect_response=False)
        page = self.client.get(reverse('products:register'))
        self.assertContains(page, 'You were invited by')
        self.client.post(reverse('products:register'), {
            'username': username, 'email': f'{username}@example.com',
            'password': 'longpassword1', 'password_confirm': 'longpassword1',
        })
        return User.objects.get(username=username)

    def test_signup_through_link_records_referral(self):
        friend = self._signup_via_link()
        self.assertEqual(friend.referral_record.referrer, self.referrer)
        self.assertFalse(friend.referral_record.reward_paid)

    def test_first_paid_order_pays_referrer_once(self):
        friend = self._signup_via_link()
        Order.objects.create(user=friend, status='processing', payment_status='unpaid', is_paid=False)
        self.assertFalse(Wallet.objects.filter(user=self.referrer, balance__gt=0).exists())

        Order.objects.create(user=friend, status='processing', payment_status='paid', is_paid=True)
        Order.objects.create(user=friend, status='processing', payment_status='paid', is_paid=True)
        wallet = Wallet.objects.get(user=self.referrer)
        self.assertEqual(wallet.balance, 1000.0)
        self.assertEqual(wallet.transactions.filter(transaction_type='reward').count(), 1)

    def test_tampered_code_is_rejected(self):
        code = self.referrals.referral_code_for(self.referrer)
        forged = code.split('-')[0] + '-deadbeef'
        response = self.client.get(reverse('products:referral', args=[forged]))
        self.assertRedirects(response, reverse('products:register'), fetch_redirect_response=False)
        self.assertNotIn(self.referrals.SESSION_KEY, self.client.session)

    def test_referrals_page_shows_personal_link(self):
        self.client.login(username='ada', password='pass12345')
        response = self.client.get(reverse('products:referrals'))
        self.assertContains(response, self.referrals.referral_code_for(self.referrer))

    def test_cart_invite_button_uses_personal_link(self):
        self.client.login(username='ada', password='pass12345')
        product = Product.objects.create(name='Widget', price=20.0, stock=10, image_url='http://a.png')
        self.client.get(reverse('products:add-to-cart', args=[product.id]))
        response = self.client.get(reverse('products:view-cart'))
        self.assertContains(response, self.referrals.referral_code_for(self.referrer))


class AddressFlowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='addr', password='pass12345', first_name='Tolu', last_name='Ade')
        self.client.login(username='addr', password='pass12345')
        self.valid = {
            'full_name': 'Tolu Ade', 'phone': '0803 123 4567', 'street_address': '12 Admiralty Way',
            'landmark': 'opposite Shoprite', 'city': 'Lekki', 'state': 'Lagos', 'postal_code': '',
            'address_type': 'home',
        }

    def test_adding_from_checkout_returns_to_checkout_with_address_selected(self):
        checkout = reverse('products:checkout')
        response = self.client.post(f"{reverse('products:add-address')}?next={checkout}", self.valid)
        address = UserAddress.objects.get(user=self.user)
        self.assertRedirects(response, f'{checkout}?address={address.pk}', fetch_redirect_response=False)
        self.assertTrue(address.is_default)  # first address becomes default
        self.assertEqual(address.phone, '08031234567')
        self.assertIn('near opposite Shoprite', address.street_address)

        session = self.client.session
        session['cart'] = {str(Product.objects.create(name='W', price=5.0, stock=3, image_url='http://a.png').pk): 1}
        session.save()
        page = self.client.get(f'{checkout}?address={address.pk}')
        self.assertEqual(page.context['selected_address_id'], address.pk)

    def test_without_next_returns_to_address_book_and_ignores_offsite_next(self):
        response = self.client.post(reverse('products:add-address'), self.valid)
        self.assertRedirects(response, reverse('products:addresses'), fetch_redirect_response=False)
        response = self.client.post(f"{reverse('products:add-address')}?next=https://evil.example.com/", self.valid)
        self.assertRedirects(response, reverse('products:addresses'), fetch_redirect_response=False)

    def test_invalid_form_keeps_values_and_shows_field_errors(self):
        data = dict(self.valid, phone='abc', state='Atlantis')
        response = self.client.post(reverse('products:add-address'), data)
        self.assertEqual(response.status_code, 200)
        self.assertIn('phone', response.context['errors'])
        self.assertIn('state', response.context['errors'])
        self.assertContains(response, 'value="12 Admiralty Way"')
        self.assertFalse(UserAddress.objects.exists())

    def test_only_one_default_and_deleting_default_promotes_another(self):
        self.client.post(reverse('products:add-address'), self.valid)
        self.client.post(reverse('products:add-address'), dict(self.valid, street_address='5 Allen Avenue', is_default='on'))
        first, second = UserAddress.objects.order_by('created_at', 'id')
        self.assertFalse(first.is_default)
        self.assertTrue(UserAddress.objects.get(pk=second.pk).is_default)

        self.client.post(reverse('products:delete-address', args=[second.pk]))
        self.assertTrue(UserAddress.objects.get(pk=first.pk).is_default)

    def test_set_default_switches_default(self):
        self.client.post(reverse('products:add-address'), self.valid)
        self.client.post(reverse('products:add-address'), dict(self.valid, street_address='5 Allen Avenue'))
        first, second = UserAddress.objects.order_by('created_at', 'id')
        self.client.post(reverse('products:set-default-address', args=[second.pk]))
        self.assertEqual(list(UserAddress.objects.filter(is_default=True).values_list('pk', flat=True)), [second.pk])


class SafetyAndCouponTests(TestCase):
    def setUp(self):
        User.objects.create_user(username='safe', password='pass12345')
        self.client.login(username='safe', password='pass12345')
        product = Product.objects.create(name='W', price=5000.0, stock=3, image_url='http://a.png')
        session = self.client.session
        session['cart'] = {str(product.pk): 1}
        session.save()

    def test_stay_safe_page_and_footer_link(self):
        response = self.client.get(reverse('products:stay-safe'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'never ask for your card PIN, OTP')
        self.assertContains(response, 'official channel')
        self.assertContains(self.client.get(reverse('products:product-list')), reverse('products:stay-safe'))

    def test_checkout_shows_scam_warning_and_is_the_only_coupon_entry(self):
        checkout = self.client.get(reverse('products:checkout'))
        self.assertContains(checkout, 'Stay safe from scams.')
        self.assertContains(checkout, 'id="coupon-code"')
        cart = self.client.get(reverse('products:view-cart'))
        self.assertNotContains(cart, 'id="coupon-code"')
        self.assertNotContains(cart, 'Spin the wheel')
        self.assertContains(cart, 'add it at checkout')

    def test_spin10_is_no_longer_created_on_demand(self):
        from .models import Coupon
        response = self.client.post(reverse('products:api-apply-coupon'), data='{"code": "SPIN10"}', content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Coupon.objects.filter(code__iexact='SPIN10', is_active=True).exists())

    def test_order_email_links_to_real_site_and_warns_about_scams(self):
        from django.template.loader import render_to_string
        buyer = User.objects.create_user(username='buyer-email', password='x')
        order = Order.objects.create(user=buyer, is_paid=True, payment_status='paid')
        html = render_to_string('emails/order_confirmation.html', {
            'order': order, 'items': [], 'total': 0, 'site_url': 'https://shop.example.ng', 'user': buyer,
        })
        self.assertIn(f'https://shop.example.ng/products/orders/{order.id}/track/', html)
        self.assertIn('https://shop.example.ng/products/stay-safe/', html)
        self.assertNotIn('redcart.com', html)


class EmailDeliveryTests(TestCase):
    """Newsletter + password reset must actually hand a message to the mail backend."""

    def test_newsletter_signup_sends_confirmation(self):
        from django.core import mail
        response = self.client.post(reverse('products:newsletter-signup'), {'email': 'reader@example.com'},
                                    HTTP_REFERER='http://testserver/products/about/')
        self.assertRedirects(response, 'http://testserver/products/about/', fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['reader@example.com'])
        self.assertIn('unsubscribe', mail.outbox[0].alternatives[0][0].lower())

    def test_newsletter_rejects_invalid_email(self):
        from django.core import mail
        self.client.post(reverse('products:newsletter-signup'), {'email': 'not-an-email'})
        self.assertEqual(len(mail.outbox), 0)

    def test_password_reset_email_has_working_link(self):
        from django.core import mail
        User.objects.create_user(username='forgetful', email='forgetful@example.com', password='old-pass-123')
        response = self.client.post(reverse('products:password-reset'), {'email': 'forgetful@example.com'})
        self.assertRedirects(response, reverse('products:password-reset-done'), fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        html = message.alternatives[0][0]
        import re
        link = re.search(r'https?://[^/\s"]+(/products/password-reset-confirm/[^"\s<]+)', html).group(1)
        self.assertIn(link, message.body)  # plain-text and HTML versions match
        follow = self.client.get(link, follow=True)
        self.assertEqual(follow.status_code, 200)
        self.assertContains(follow, 'new_password1')

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend', EMAIL_HOST_USER='', EMAIL_HOST_PASSWORD='')
    def test_unconfigured_provider_shows_friendly_error_instead_of_hanging(self):
        User.objects.create_user(username='u2', email='u2@example.com', password='x-pass-123')
        response = self.client.post(reverse('products:password-reset'), {'email': 'u2@example.com'})
        self.assertEqual(response.status_code, 200)
        from django.contrib.messages import get_messages
        texts = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("can't send emails right now" in t for t in texts), texts)

    @override_settings(SOCIAL_LINKS={'facebook': 'https://facebook.com/redcart.ng', 'instagram': ''}, WHATSAPP_NUMBER='0803 123 4567')
    def test_footer_shows_only_configured_social_links_and_whatsapp_chat(self):
        page = self.client.get(reverse('products:about'))
        self.assertContains(page, 'https://facebook.com/redcart.ng')
        self.assertNotContains(page, 'bi-instagram')
        self.assertContains(page, 'https://wa.me/2348031234567')
        self.assertContains(page, '+234 803 123 4567')


class ContactPageTests(TestCase):
    def _post(self, **overrides):
        data = {'name': 'Ngozi', 'email': 'ngozi@example.com', 'topic': 'order', 'order_number': '1042',
                'subject': 'Order not arrived', 'message': 'My order from last week has not arrived yet.'}
        data.update(overrides)
        return self.client.post(reverse('products:contact'), data)

    def test_valid_message_is_saved_and_both_emails_sent_safely(self):
        from django.core import mail
        from .models import ContactFormSubmission
        response = self._post(name='<b>Evil</b>', message='Click <a href="http://phish.example">here</a> now please')
        self.assertRedirects(response, f"{reverse('products:contact')}?sent=1", fetch_redirect_response=False)
        submission = ContactFormSubmission.objects.get()
        self.assertEqual(submission.subject, '[Order or delivery] Order not arrived (Order 1042)')
        self.assertEqual(len(mail.outbox), 2)
        team, receipt = mail.outbox
        self.assertEqual(team.reply_to, ['ngozi@example.com'])
        self.assertIn('phish.example', team.body)  # team sees the full message as plain text
        receipt_html = receipt.alternatives[0][0]
        self.assertEqual(receipt.to, ['ngozi@example.com'])
        self.assertNotIn('phish.example', receipt_html)  # customer receipt never echoes the message
        self.assertNotIn('<b>Evil</b>', receipt_html)    # and the name is HTML-escaped
        self.assertIn('&lt;b&gt;Evil&lt;/b&gt;', receipt_html)

    def test_invalid_form_keeps_input_and_shows_errors(self):
        response = self._post(email='nope', topic='', message='short')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.context['errors']), {'email', 'topic', 'message'})
        self.assertContains(response, 'value="Order not arrived"')

    def test_honeypot_and_rate_limit(self):
        from django.core import mail
        from django.core.cache import cache
        from .models import ContactFormSubmission
        cache.clear()
        self._post(website='http://spam.example')
        self.assertFalse(ContactFormSubmission.objects.exists())
        for _ in range(6):
            self._post()
        self.assertEqual(ContactFormSubmission.objects.count(), 5)
        cache.clear()

    def test_topic_is_preselected_from_link_and_page_renders(self):
        response = self.client.get(reverse('products:contact'), {'topic': 'scam'})
        self.assertContains(response, 'value="scam" checked')
        self.assertContains(response, 'How can we help?')


class PageHealthTests(TestCase):
    """Pages that previously crashed or showed fake data."""

    def setUp(self):
        self.user = User.objects.create_user(username='health', password='pass12345', first_name='Ada')
        self.product = Product.objects.create(name='Widget', price=100.0, stock=5, image_url='http://a.png')

    def test_reviews_page_uses_real_reviews_and_hides_flagged_ones(self):
        Review.objects.create(user=self.user, product=self.product, rating=4, review_text='Solid product', moderation_status='approved')
        other = User.objects.create_user(username='bot', password='x')
        Review.objects.create(user=other, product=self.product, rating=1, review_text='SPAM SPAM', moderation_status='hidden')
        response = self.client.get(reverse('products:reviews'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_reviews'], 1)
        self.assertEqual(response.context['average_rating'], 4)
        self.assertContains(response, 'Solid product')
        self.assertNotContains(response, 'SPAM SPAM')

    def test_reviews_page_empty_state(self):
        self.assertContains(self.client.get(reverse('products:reviews')), 'No reviews yet')

    def test_account_pages_render(self):
        self.client.login(username='health', password='pass12345')
        for name in ['payment-methods', 'profile', 'wallet', 'my-tickets', 'addresses', 'referrals', 'notification-center']:
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(f'products:{name}')).status_code, 200)

    @override_settings(DEBUG=False)
    def test_missing_page_uses_store_404(self):
        response = self.client.get('/no-such-page/')
        self.assertEqual(response.status_code, 404)
        self.assertContains(response, "We couldn't find that page", status_code=404)


class VisitorAnalyticsTests(TestCase):
    BROWSER = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0 Safari/537.36'

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def test_guest_counted_once_per_day_and_bots_ignored(self):
        from .models import DailyVisitor
        self.client.get(reverse('products:about'), HTTP_USER_AGENT=self.BROWSER)
        self.client.get(reverse('products:faq'), HTTP_USER_AGENT=self.BROWSER)  # same cookie, same day
        self.assertEqual(DailyVisitor.objects.count(), 1)
        self.assertTrue(DailyVisitor.objects.get().visitor_key.startswith('a:'))

        bot = Client()
        bot.get(reverse('products:about'), HTTP_USER_AGENT='Googlebot/2.1')
        bot.get('/healthz/', HTTP_USER_AGENT=self.BROWSER)
        self.assertEqual(DailyVisitor.objects.count(), 1)

    def test_signed_in_user_counted_by_account(self):
        from .models import DailyVisitor
        user = User.objects.create_user(username='visitor', password='pass12345')
        self.client.login(username='visitor', password='pass12345')
        self.client.get(reverse('products:about'), HTTP_USER_AGENT=self.BROWSER)
        row = DailyVisitor.objects.get()
        self.assertEqual(row.visitor_key, f'u:{user.pk}')
        self.assertEqual(row.user, user)

    def test_dashboard_is_staff_only_and_shows_counts(self):
        from datetime import timedelta
        from django.utils import timezone
        from .models import DailyVisitor
        today = timezone.localdate()
        DailyVisitor.objects.create(date=today, visitor_key='a:1')
        DailyVisitor.objects.create(date=today, visitor_key='a:2')
        DailyVisitor.objects.create(date=today - timedelta(days=3), visitor_key='a:1')
        DailyVisitor.objects.create(date=today - timedelta(days=20), visitor_key='a:3')

        User.objects.create_user(username='shopper', password='pass12345')
        self.client.login(username='shopper', password='pass12345')
        self.assertRedirects(self.client.get(reverse('products:dashboard')), reverse('products:product-list'), fetch_redirect_response=False)

        User.objects.create_user(username='boss', password='pass12345', is_staff=True)
        self.client.login(username='boss', password='pass12345')
        response = self.client.get(reverse('products:dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['dau'], 2)
        self.assertEqual(response.context['wau'], 2)
        self.assertEqual(response.context['mau'], 3)
        self.assertEqual(response.context['returning'], 1)
        self.assertEqual(len(response.context['chart']), 30)


@override_settings(SITE_URL='https://shop.example.ng', CRON_SECRET='s3cret-cron')
class DailyNewsletterTests(TestCase):
    """The daily email: right people, once a day, working unsubscribe, protected trigger."""

    def setUp(self):
        from .models import Newsletter
        self.p1 = Product.objects.create(name='Infinix Zero 30', price=470000, stock=5, category='Phones', image_url='https://img.example/1.jpg')
        self.p2 = Product.objects.create(name='Dell XPS 15', price=3200000, stock=2, category='Laptops', image_url='https://img.example/2.jpg',
                                         sale_price=2900000, sale_ends_at=timezone.now() + timedelta(hours=6))
        Product.objects.create(name='Sold out thing', price=1000, stock=0, category='Other', image_url='x')
        self.ada = Newsletter.objects.create(email='ada@example.com')
        self.bob = Newsletter.objects.create(email='bob@example.com')
        Newsletter.objects.create(email='gone@example.com', subscribed=False)

    def test_sends_once_per_subscriber_per_day(self):
        from django.core import mail
        from .newsletter import send_daily_newsletter
        result = send_daily_newsletter()
        self.assertEqual(result['sent'], 2)
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ['ada@example.com', 'bob@example.com'])
        again = send_daily_newsletter()  # a second run the same day sends nothing
        self.assertEqual(again['sent'], 0)
        self.assertEqual(len(mail.outbox), 2)

    def test_email_has_deal_flash_sale_and_one_click_unsubscribe(self):
        from django.core import mail
        from .newsletter import send_daily_newsletter
        send_daily_newsletter()
        msg = next(m for m in mail.outbox if m.to == ['ada@example.com'])
        html = msg.alternatives[0][0]
        self.assertIn('Deal of the day', html)
        self.assertIn('Dell XPS 15', html)  # live flash sale
        self.assertNotIn('Sold out thing', html)
        self.ada.refresh_from_db()
        url = f'https://shop.example.ng/products/newsletter/unsubscribe/{self.ada.token}/'
        self.assertIn(url, html)
        self.assertEqual(msg.extra_headers['List-Unsubscribe'], f'<{url}>')

    def test_one_click_unsubscribe(self):
        from .newsletter import send_daily_newsletter
        send_daily_newsletter()
        self.ada.refresh_from_db()
        path = reverse('products:newsletter-unsubscribe-token', args=[self.ada.token])
        self.assertContains(self.client.get(path), 'ada@example.com')
        self.client.post(path)
        self.ada.refresh_from_db()
        self.assertFalse(self.ada.subscribed)
        self.assertEqual(self.client.get(reverse('products:newsletter-unsubscribe-token', args=['wrong'])).status_code, 404)

    def test_cron_endpoint_requires_the_secret(self):
        from django.core import mail
        url = reverse('products:cron-daily-newsletter')
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(self.client.get(url, HTTP_AUTHORIZATION='Bearer nope').status_code, 401)
        self.assertEqual(len(mail.outbox), 0)
        response = self.client.get(url, HTTP_AUTHORIZATION='Bearer s3cret-cron')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['sent'], 2)

    @override_settings(CRON_SECRET='')
    def test_cron_endpoint_is_off_without_a_secret(self):
        self.assertEqual(self.client.get(reverse('products:cron-daily-newsletter')).status_code, 503)

    def test_one_failure_does_not_stop_the_rest(self):
        from unittest.mock import patch
        from .newsletter import send_daily_newsletter
        real_send = __import__('django.core.mail', fromlist=['EmailMultiAlternatives']).EmailMultiAlternatives.send
        def flaky(msg, *a, **k):
            if msg.to == ['ada@example.com']:
                raise OSError('mailbox down')
            return real_send(msg, *a, **k)
        with patch('django.core.mail.EmailMultiAlternatives.send', flaky), self.assertLogs('products.newsletter', level='ERROR'):
            result = send_daily_newsletter()
        self.assertEqual((result['sent'], result['failed'], result['remaining']), (1, 1, 1))


class CustomersDashboardTests(TestCase):
    """Staff can see who signed up, with emails; customers can't."""

    def setUp(self):
        from .models import Newsletter
        self.staff = User.objects.create_user('boss', email='boss@redcart.ng', password='x', is_staff=True)
        self.ada = User.objects.create_user('ada', email='ada@example.com', password='x', first_name='Ada', last_name='Obi')
        self.bayo = User.objects.create_user('bayo', email='bayo@example.com', password='x')
        Newsletter.objects.create(email='ada@example.com')
        Order.objects.create(user=self.ada, is_paid=True, payment_status='paid', subtotal=50000)

    def test_customers_cannot_see_it(self):
        self.client.login(username='ada', password='x')
        response = self.client.get(reverse('products:customers'))
        self.assertEqual(response.status_code, 302)

    def test_staff_see_everyone_with_email_orders_and_newsletter(self):
        self.client.login(username='boss', password='x')
        response = self.client.get(reverse('products:customers'))
        self.assertContains(response, 'ada@example.com')
        self.assertContains(response, 'bayo@example.com')
        self.assertContains(response, 'Ada Obi')
        self.assertContains(response, '₦50,000')
        self.assertContains(response, '✓ Yes')

    def test_search_and_filters(self):
        self.client.login(username='boss', password='x')
        r = self.client.get(reverse('products:customers'), {'q': 'bayo'})
        self.assertContains(r, 'bayo@example.com')
        self.assertNotContains(r, 'ada@example.com')
        r = self.client.get(reverse('products:customers'), {'buyers': '1'})
        self.assertContains(r, 'ada@example.com')
        self.assertNotContains(r, 'bayo@example.com')
        r = self.client.get(reverse('products:customers'), {'newsletter': '1', 'period': 'today'})
        self.assertContains(r, 'ada@example.com')

    def test_csv_export(self):
        self.client.login(username='boss', password='x')
        r = self.client.get(reverse('products:customers'), {'export': 'csv'})
        self.assertEqual(r['Content-Type'], 'text/csv')
        body = r.content.decode()
        self.assertIn('ada@example.com', body)
        self.assertIn('Email', body)

    def test_analytics_dashboard_lists_newest_signups(self):
        self.client.login(username='boss', password='x')
        r = self.client.get(reverse('products:dashboard'))
        self.assertContains(r, 'Newest sign-ups')
        self.assertContains(r, 'bayo@example.com')


@override_settings(PAYSTACK_SECRET_KEY='sk_test_not_real')
class PaystackVerifyTests(TestCase):
    """The server must verify the payment itself and never trust what the browser says was paid."""

    def setUp(self):
        self.user = User.objects.create_user(username='payer', password='pass', email='payer@example.com')
        self.client.login(username='payer', password='pass')
        self.product = Product.objects.create(name='Phone', price=50000.0, stock=5, image_url='http://a.png')
        self.address = UserAddress.objects.create(
            user=self.user, full_name='Payer One', phone='08000000000',
            street_address='1 Test Road', city='Minna', state='Niger', postal_code='920001',
        )
        session = self.client.session
        session['cart'] = {str(self.product.id): 2}  # cart total 100000.00
        session.save()

    def _paystack_says(self, kobo, status='success'):
        resp = Mock()
        resp.json.return_value = {
            'status': True,
            'data': {
                'status': status,
                'amount': kobo,
                'gateway_response': 'Successful',
                'metadata': {'shipping_address_id': self.address.id},
            },
        }
        return resp

    def _pending(self, reference, user=None, purpose='order'):
        PendingPayment.objects.get_or_create(reference=reference, defaults={
            'user': user or self.user, 'purpose': purpose, 'amount_kobo': 10000000,
            'cart': {str(self.product.id): {'quantity': 2, 'price': 50000.0}} if purpose == 'order' else {},
            'shipping_address': self.address, 'session_key': self.client.session.session_key,
        })

    def _webhook(self, reference, kobo=10000000, secret='sk_test_not_real'):
        body = json.dumps({'event': 'charge.success', 'data': {
            'reference': reference, 'status': 'success', 'amount': kobo, 'currency': 'NGN'}}).encode()
        signature = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
        return Client(enforce_csrf_checks=True).post(
            reverse('paystack-webhook'), body, content_type='application/json',
            HTTP_X_PAYSTACK_SIGNATURE=signature)

    def test_webhook_creates_the_order_without_the_browser(self):
        self._pending('ref-hook')
        self.assertEqual(self._webhook('ref-hook').status_code, 200)
        self._webhook('ref-hook')  # Paystack retries
        self.assertEqual(Order.objects.count(), 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.available_stock, 3)
        self.assertEqual(self.client.session['cart'], {})
        self._verify(kobo=10000000, reference='ref-hook')
        self.assertEqual(Order.objects.count(), 1)

    def test_webhook_rejects_a_bad_signature(self):
        self._pending('ref-forged')
        self.assertEqual(self._webhook('ref-forged', secret='wrong').status_code, 401)
        self.assertEqual(Order.objects.count(), 0)

    def test_webhook_flags_a_wrong_amount(self):
        self._pending('ref-short')
        self._webhook('ref-short', kobo=100)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(PendingPayment.objects.get(reference='ref-short').status, 'review')

    def test_another_users_reference_is_refused(self):
        other = User.objects.create_user(username='other', password='pass')
        self._pending('ref-theirs', user=other)
        self._verify(kobo=10000000, reference='ref-theirs')
        self.assertEqual(Order.objects.count(), 0)

    def test_wallet_top_up_cannot_be_reused_as_an_order(self):
        self._pending('ref-wallet', purpose='wallet')
        self._webhook('ref-wallet')
        self._webhook('ref-wallet')
        self._verify(kobo=10000000, reference='ref-wallet')
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 100000.0)

    def test_start_works_out_the_amount_on_the_server(self):
        r = self.client.post(reverse('paystack-start'), json.dumps(
            {'purpose': 'order', 'shipping_address_id': self.address.id, 'amount': 1}),
            content_type='application/json')
        self.assertEqual(r.json()['amount_kobo'], 10000000)

    def _verify(self, kobo, reference='ref-123', status='success'):
        self._pending(reference)
        with patch('requests.get', return_value=self._paystack_says(kobo, status)):
            return self.client.get(reverse('paystack-verify'), {'reference': reference}, follow=True)

    def test_amount_mismatch_creates_no_order_and_keeps_the_cart(self):
        response = self._verify(kobo=10000)  # customer paid 100.00, cart is worth 100000.00
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(self.client.session['cart'], {str(self.product.id): 2})
        self.assertContains(response, 'Payment amount does not match the order total.')

    def test_matching_amount_creates_exactly_one_order(self):
        self._verify(kobo=10000000)
        self.assertEqual(Order.objects.filter(user=self.user).count(), 1)
        self.assertEqual(self.client.session['cart'], {})

    def test_same_reference_cannot_create_a_second_order(self):
        self._verify(kobo=10000000, reference='ref-dup')
        # customer refills the cart and replays the same reference
        session = self.client.session
        session['cart'] = {str(self.product.id): 2}
        session.save()
        response = self._verify(kobo=10000000, reference='ref-dup')
        self.assertEqual(Order.objects.filter(user=self.user).count(), 1)
        self.assertContains(response, 'already been processed')

    def test_unsuccessful_payment_creates_no_order(self):
        self._verify(kobo=10000000, status='failed')
        self.assertEqual(Order.objects.count(), 0)


@override_settings(GOOGLE_LOGIN=True)
class LastUsedLoginBadgeTests(TestCase):
    def test_login_page_marks_sign_in_methods_and_reads_server_cookie(self):
        r = self.client.get(reverse('products:login'))
        self.assertContains(r, 'data-login-method="google"')
        self.assertContains(r, 'data-login-method="password"')
        self.assertContains(r, 'redcart_last_login')
        self.assertNotContains(r, 'data-login-record')

    def test_register_page_has_no_record_hook_and_only_badges_google(self):
        r = self.client.get(reverse('products:register'))
        self.assertContains(r, 'data-login-method="google"')
        self.assertNotContains(r, 'data-login-record')
        self.assertNotContains(r, 'data-login-method="password"')

    def test_password_login_sets_cookie_only_on_success(self):
        from django.contrib.auth import get_user_model
        get_user_model().objects.create_user('lu', 'lu@example.com', 'pw-12345-xyz')
        bad = self.client.post(reverse('products:login'), {'username_or_email': 'lu', 'password': 'wrong'})
        self.assertNotIn('redcart_last_login', bad.cookies)
        self.client.post(reverse('products:login'), {'username_or_email': 'lu', 'password': 'pw-12345-xyz'})
        self.assertEqual(self.client.cookies['redcart_last_login'].value, 'password')

    def test_method_for_google_paths(self):
        from types import SimpleNamespace
        from products.last_login import method_for
        self.assertEqual(method_for(SimpleNamespace(path='/accounts/google/login/callback/')), 'google')
        self.assertEqual(method_for(SimpleNamespace(path='/auth/google/callback/')), 'google')
        self.assertEqual(method_for(SimpleNamespace(path='/login/')), 'password')

    def test_registration_does_not_set_cookie(self):
        r = self.client.get(reverse('products:register'))
        self.assertNotIn('redcart_last_login', r.cookies)


class CheckoutSafetyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='safe', password='pass', email='safe@example.com')
        self.client.login(username='safe', password='pass')
        self.product = Product.objects.create(name='Lamp', price=1000.0, stock=2, image_url='http://a.png')
        self.address = UserAddress.objects.create(
            user=self.user, full_name='Safe', phone='08000000000',
            street_address='1 Test Road', city='Minna', state='Niger', postal_code='920001')

    def _cart(self, cart):
        session = self.client.session
        session['cart'] = cart
        session.save()

    def _checkout(self, channel):
        return self.client.post(reverse('products:confirm-payment'), json.dumps(
            {'payment_channel': channel, 'shipping_address_id': self.address.id}),
            content_type='application/json')

    def test_empty_cart_makes_no_order(self):
        for channel in ('wallet', 'cod'):
            self.assertEqual(self._checkout(channel).status_code, 400)
        self.assertEqual(Order.objects.count(), 0)

    def test_cannot_order_more_than_stock(self):
        self._cart({str(self.product.id): 3})
        self.assertEqual(self._checkout('cod').status_code, 400)
        start = self.client.post(reverse('paystack-start'), json.dumps(
            {'purpose': 'order', 'shipping_address_id': self.address.id}), content_type='application/json')
        self.assertEqual(start.status_code, 400)
        self.assertEqual(Order.objects.count(), 0)

    def test_cart_stops_at_the_stock_level(self):
        for _ in range(4):
            self.client.get(reverse('products:add-to-cart', args=[self.product.id]))
        self.assertEqual(self.client.session['cart'], {str(self.product.id): 2})
        r = self.client.post(reverse('products:update-cart'), json.dumps(
            {'product_id': self.product.id, 'quantity': 5}), content_type='application/json')
        self.assertEqual(r.status_code, 400)

    def test_wallet_order_takes_money_and_stock_together(self):
        Wallet.objects.create(user=self.user, balance=5000)
        self._cart({str(self.product.id): 2})
        self.assertEqual(self._checkout('wallet').status_code, 200)
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 3000)
        self.product.refresh_from_db()
        self.assertEqual(self.product.available_stock, 0)

    def test_failure_midway_keeps_the_money(self):
        Wallet.objects.create(user=self.user, balance=5000)
        self._cart({str(self.product.id): 1})
        with patch('products.payments.update_stock', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                self._checkout('wallet')
        self.assertEqual(Wallet.objects.get(user=self.user).balance, 5000)
        self.assertEqual(Order.objects.count(), 0)


class OneShopTests(TestCase):
    """Pages that used to be empty, undesigned or made up."""

    def test_every_public_page_opens(self):
        names = ['landing', 'product-list', 'login', 'register', 'password-reset', 'password-reset-done', 'faq', 'about', 'blog',
                 'reviews', 'contact', 'terms-of-service', 'privacy-policy', 'cookie-policy', 'buyer-protection', 'stay-safe', 'notification-center']
        for name in names:
            with self.subTest(name):
                self.assertEqual(self.client.get(reverse('products:' + name)).status_code, 200)

    def test_every_account_page_uses_the_same_menu(self):
        self.client.force_login(User.objects.create_user('same', 'same@example.com', 'pw-12345-xyz'))
        for name in ['account-dashboard', 'profile', 'wallet', 'payment-methods', 'addresses', 'wishlist', 'referrals', 'notification-center', 'my-tickets', 'create-ticket']:
            with self.subTest(name):
                self.assertContains(self.client.get(reverse('products:' + name)), 'class="acc-nav"')

    def test_library_sign_in_goes_to_the_shop_sign_in_and_keeps_next(self):
        r = self.client.get('/accounts/login/?next=/products/wallet/')
        self.assertRedirects(r, reverse('products:login') + '?next=/products/wallet/', fetch_redirect_response=False)

    def test_questions_show_answers_before_the_database_has_any(self):
        self.assertContains(self.client.get(reverse('products:faq')), 'How does bargaining work?')

    def test_guides_open_and_unknown_ones_are_not_found(self):
        from products.articles import ARTICLES
        for a in ARTICLES:
            self.assertContains(self.client.get(reverse('products:article', args=[a['slug']])), a['title'])
        self.assertEqual(self.client.get(reverse('products:article', args=['nope'])).status_code, 404)

    def test_google_button_hides_when_google_is_not_set_up(self):
        with override_settings(GOOGLE_LOGIN=False):
            self.assertNotContains(self.client.get(reverse('products:login')), 'Continue with Google')
        with override_settings(GOOGLE_LOGIN=True):
            self.assertContains(self.client.get(reverse('products:login')), 'Continue with Google')

    def test_no_invented_people_or_phone_number(self):
        for name in ['about', 'blog', 'terms-of-service', 'privacy-policy', 'cookie-policy', 'register']:
            r = self.client.get(reverse('products:' + name))
            for lie in ['Sarah Johnson', '10K+', '801 234 5678', 'Victoria Island', 'millions']:
                self.assertNotContains(r, lie)


class DashboardUserCountTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user('boss', 'boss@example.com', 'pw-12345678', is_staff=True, is_superuser=True)
        User.objects.create_user('quiet', 'quiet@example.com', 'pw-12345678')
        self.client.force_login(self.staff)

    def test_dashboard_counts_logins(self):
        response = self.client.get(reverse('products:dashboard'))
        self.assertEqual(response.context['users_total'], 2)
        self.assertEqual(response.context['logged_in_today'], 1)
        self.assertEqual(response.context['never_logged_in'], 1)

    def test_customers_never_logged_in_filter(self):
        response = self.client.get(reverse('products:customers'), {'login': 'never'})
        self.assertEqual([u.username for u in response.context['page']], ['quiet'])

    def test_admin_home_links_to_dashboard(self):
        self.assertContains(self.client.get('/admin/'), reverse('products:dashboard'))


@override_settings(GROQ_MODEL='main-model', GROQ_FALLBACK_MODELS='spare-model,qwen/last', GROQ_API_KEY='test-key')
class GroqRateLimitTests(TestCase):
    def test_rate_limited_main_model_falls_back(self):
        busy = requests.Response()
        busy.status_code = 429
        good = Mock()
        good.json.return_value = {'choices': [{'message': {'content': 'Hello there.'}}]}
        with patch('products.utils.requests.post', side_effect=[busy, good]) as post:
            self.assertEqual(utils._call_groq('hi'), 'Hello there.')
        self.assertEqual(post.call_args.kwargs['json']['model'], 'spare-model')

    def test_third_model_is_used_when_two_are_full(self):
        busy = requests.Response()
        busy.status_code = 429
        good = Mock()
        good.json.return_value = {'choices': [{'message': {'content': 'Hello there.'}}]}
        with patch('products.utils.requests.post', side_effect=[busy, busy, good]) as post:
            self.assertEqual(utils._call_groq('hi'), 'Hello there.')
        self.assertEqual(post.call_args.kwargs['json']['reasoning_effort'], 'none')

    def test_policy_question_still_answered_when_ai_is_full(self):
        with patch('products.utils._call_groq', return_value=None) as call:
            reply = utils.get_ai_chat_response('How long does shipping take?')
        self.assertIn('2-5 business days', reply)
        self.assertEqual(call.call_count, 1)
