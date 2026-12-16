from datetime import datetime, timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .analytics import get_store_analytics
from .models import Order, OrderItem, Product, ReturnRequest


class StoreAnalyticsTests(TestCase):
    def setUp(self):
        self.tz = timezone.get_current_timezone()
        self.now = timezone.make_aware(datetime(2025, 5, 20, 12, 0), self.tz)
        self.customer = User.objects.create_user(username="buyer-a", email="private-a@example.test")
        self.new_customer = User.objects.create_user(username="buyer-b", email="private-b@example.test")
        self.staff = User.objects.create_user(username="analyst", password="pass12345", is_staff=True)

    def order(self, user=None, *, at=None, amount=0, discount=0, paid=True,
              payment_status="paid", status="confirmed"):
        at = at or self.now - timedelta(days=1)
        order = Order.objects.create(
            user=user or self.customer,
            subtotal=amount,
            discount=discount,
            is_paid=paid,
            payment_status=payment_status,
            status=status,
        )
        Order.objects.filter(pk=order.pk).update(created_at=at)
        return order

    def analytics(self, period="30"):
        return get_store_analytics(period, now=self.now)

    def test_only_successfully_paid_non_cancelled_orders_contribute_to_sales(self):
        self.order(amount=100, discount=10)
        self.order(amount=500, paid=False, payment_status="unpaid", status="pending")
        self.order(amount=90, status="cancelled")
        self.order(amount=80, payment_status="refunded", status="refunded")

        sales = self.analytics()["sales"]
        self.assertEqual(sales["paid_orders"], 1)
        self.assertEqual(sales["gross_sales"], 100)
        self.assertEqual(sales["discounts"], 10)
        self.assertEqual(sales["net_sales"], 90)
        self.assertEqual(sales["average_order_value"], 90)
        statuses = self.analytics()["orders"]
        self.assertEqual(statuses["pending"], 1)
        self.assertEqual(statuses["cancelled"], 1)
        self.assertEqual(statuses["refunded"], 1)

    def test_old_dated_mismatch_is_not_assumed_paid_or_used_as_purchase_history(self):
        reporting_now = timezone.make_aware(datetime(2025, 5, 20, 12, 0), self.tz)
        old_mismatch = timezone.make_aware(datetime(2025, 4, 20, 12, 0), self.tz)
        self.order(at=old_mismatch, amount=75, paid=True, payment_status="unpaid", status="pending")
        self.order(at=reporting_now - timedelta(days=1), amount=125)

        result = get_store_analytics("30", now=reporting_now)
        self.assertEqual(result["sales"]["paid_orders"], 1)
        self.assertEqual(result["sales"]["gross_sales"], 125)
        self.assertEqual(result["customers"]["purchasing_customers"], 1)
        self.assertEqual(result["customers"]["first_time_purchasers"], 1)
        self.assertEqual(result["customers"]["returning_purchasers"], 0)

    def test_order_and_payment_status_counts_are_separate_for_mismatched_states(self):
        self.order(amount=10, status="cancelled", payment_status="refunded")
        self.order(amount=20, status="refunded", payment_status="refunded")
        self.order(amount=30, paid=False, status="cancelled", payment_status="unpaid")
        self.order(amount=40, status="delivered", payment_status="paid")

        result = self.analytics()
        self.assertEqual(result["orders"]["cancelled"], 2)
        self.assertEqual(result["orders"]["refunded"], 1)
        self.assertEqual(result["orders"]["delivered"], 1)
        self.assertEqual(result["payments"]["refunded"], 2)
        self.assertEqual(result["payments"]["unpaid"], 1)
        self.assertEqual(result["payments"]["paid"], 1)
        self.assertEqual(result["sales"]["paid_orders"], 1)

    def test_reconciliation_records_are_excluded_from_financial_and_customer_metrics(self):
        self.order(amount=100, discount=10)
        self.order(user=self.new_customer, amount=200, paid=True, payment_status="unpaid")
        self.order(user=self.new_customer, amount=300, paid=False, payment_status="paid")

        result = self.analytics()
        self.assertEqual(result["sales"]["paid_orders"], 1)
        self.assertEqual(result["sales"]["gross_sales"], 100)
        self.assertEqual(result["sales"]["discounts"], 10)
        self.assertEqual(result["sales"]["net_sales"], 90)
        self.assertEqual(result["sales"]["average_order_value"], 90)
        self.assertEqual(result["customers"]["purchasing_customers"], 1)
        self.assertEqual(result["customers"]["first_time_purchasers"], 1)
        self.assertEqual(result["customers"]["returning_purchasers"], 0)
        self.assertEqual(result["reconciliation"]["count"], 2)
        self.assertEqual(result["reconciliation"]["recorded_order_value"], 500)
        self.assertEqual(result["order_classification"]["recorded_paid"], 1)
        self.assertEqual(result["order_classification"]["needs_reconciliation"], 2)
        self.assertEqual(result["order_classification"]["unpaid"], 0)
        self.assertEqual(result["order_classification"]["reversed"], 0)

    def test_reversed_orders_do_not_enter_reconciliation_or_recorded_paid_sales(self):
        self.order(amount=100, paid=True, payment_status="paid", status="cancelled")
        self.order(amount=200, paid=True, payment_status="refunded", status="confirmed")
        request_refund = self.order(amount=300, paid=True, payment_status="paid", status="delivered")
        ReturnRequest.objects.create(
            order=request_refund, user=request_refund.user, reason="Return", status="refunded"
        )
        self.order(amount=400, paid=False, payment_status="unpaid", status="cancelled")

        result = self.analytics()
        self.assertEqual(result["sales"]["paid_orders"], 0)
        self.assertEqual(result["sales"]["gross_sales"], 0)
        self.assertEqual(result["sales"]["average_order_value"], 0)
        self.assertEqual(result["customers"]["purchasing_customers"], 0)
        self.assertEqual(result["reconciliation"]["count"], 0)
        self.assertEqual(result["order_classification"]["reversed"], 4)
        self.assertEqual(result["order_classification"]["recorded_paid"], 0)
        self.assertEqual(result["order_classification"]["needs_reconciliation"], 0)
        self.assertEqual(result["order_classification"]["unpaid"], 0)

    def test_multiple_refunded_return_requests_do_not_duplicate_order_value(self):
        order = self.order(amount=250, paid=True, payment_status="paid")
        ReturnRequest.objects.create(order=order, user=order.user, reason="First", status="refunded")
        ReturnRequest.objects.create(order=order, user=order.user, reason="Second", status="refunded")

        result = self.analytics()
        self.assertEqual(result["sales"]["paid_orders"], 0)
        self.assertEqual(result["sales"]["gross_sales"], 0)
        self.assertEqual(result["reconciliation"]["count"], 0)

    def test_reconciliation_value_uses_order_total_fallback_for_zero_subtotal(self):
        product = Product.objects.create(name="Legacy line", price=20, stock=5, image_url="https://example.test/item.png")
        order = self.order(
            amount=0, discount=5, paid=True, payment_status="unpaid", status="confirmed"
        )
        order.shipping_cost = 10
        order.tax = 2
        order.insurance_cost = 3
        order.save(update_fields=["shipping_cost", "tax", "insurance_cost"])
        OrderItem.objects.create(order=order, product=product, quantity=3, price=20)

        result = self.analytics()
        self.assertEqual(result["reconciliation"]["count"], 1)
        self.assertEqual(result["reconciliation"]["recorded_order_value"], 70)
        self.assertEqual(result["sales"]["paid_orders"], 0)

    def test_unpaid_orders_are_not_counted_as_recorded_paid_or_reconciliation(self):
        self.order(amount=125, paid=False, payment_status="unpaid", status="pending")

        result = self.analytics()
        self.assertEqual(result["sales"]["paid_orders"], 0)
        self.assertEqual(result["reconciliation"]["count"], 0)
        self.assertEqual(result["reconciliation"]["recorded_order_value"], 0)
        self.assertEqual(result["order_classification"]["unpaid"], 1)

    def test_zero_subtotal_uses_order_item_snapshot_as_existing_total_fallback(self):
        product = Product.objects.create(name="Test", price=20, stock=3, image_url="https://example.test/p.png")
        order = self.order(amount=0, discount=5)
        OrderItem.objects.create(order=order, product=product, quantity=3, price=20)

        sales = self.analytics()["sales"]
        self.assertEqual(sales["gross_sales"], 60)
        self.assertEqual(sales["net_sales"], 55)
        self.assertEqual(sales["average_order_value"], 55)

    def test_customer_counts_distinguish_first_and_returning_purchasers(self):
        start = timezone.make_aware(datetime(2025, 4, 21), self.tz)
        self.order(at=start - timedelta(days=1), amount=40)
        self.order(at=start + timedelta(days=2), amount=50)
        self.order(user=self.new_customer, at=start + timedelta(days=3), amount=70)
        self.order(user=self.new_customer, at=start + timedelta(days=4), amount=20)
        self.order(user=User.objects.create_user(username="unpaid"), at=start + timedelta(days=4),
                   amount=300, paid=False, payment_status="unpaid", status="pending")

        customers = self.analytics()["customers"]
        self.assertEqual(customers["purchasing_customers"], 2)
        self.assertEqual(customers["first_time_purchasers"], 1)
        self.assertEqual(customers["returning_purchasers"], 1)

    def test_period_includes_start_excludes_end_and_comparison_has_equal_duration(self):
        current_start = timezone.make_aware(datetime(2025, 5, 14), self.tz)
        current_end = self.now
        previous_start = current_start - timedelta(days=7)
        previous_end = current_end - timedelta(days=7)
        self.order(at=current_start, amount=100)
        self.order(at=current_end - timedelta(seconds=1), amount=100)
        self.order(at=current_end, amount=100)
        self.order(at=previous_start, amount=50)
        self.order(at=previous_end, amount=50)

        result = self.analytics("7")
        self.assertEqual(result["sales"]["paid_orders"], 2)
        self.assertEqual(result["sales"]["net_sales"], 200)
        self.assertEqual(result["previous_sales"]["paid_orders"], 1)
        self.assertEqual(result["previous_sales"]["net_sales"], 50)
        self.assertEqual(result["revenue_change"], 300)

    def test_today_comparison_is_matching_elapsed_window_and_visitor_limit_is_disclosed(self):
        result = self.analytics("today")
        self.assertEqual(result["period_start"].date().isoformat(), "2025-05-20")
        self.assertEqual(result["period_end"], self.now)
        self.assertEqual(result["previous_sales"]["paid_orders"], 0)
        self.assertIn("full prior date", result["comparison_note"])

    def test_empty_period_returns_zero_metrics_and_supported_periods(self):
        for period in ("today", "7", "30", "90"):
            with self.subTest(period=period):
                result = self.analytics(period)
                self.assertEqual(result["sales"]["paid_orders"], 0)
                self.assertEqual(result["sales"]["net_sales"], 0)
                self.assertEqual(result["sales"]["average_order_value"], 0)
                self.assertEqual(result["reconciliation"]["count"], 0)
                self.assertEqual(result["reconciliation"]["recorded_order_value"], 0)
                self.assertIsNone(result["revenue_change"])
                self.assertEqual(len(result["chart"]), result["period_days"])

    def test_staff_only_dashboard_and_customer_information_is_not_rendered(self):
        self.client.force_login(self.customer)
        denied = self.client.get(reverse("products:dashboard"))
        self.assertRedirects(denied, reverse("products:product-list"), fetch_redirect_response=False)

        self.client.force_login(self.staff)
        response = self.client.get(reverse("products:dashboard"), {"period": "7"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Net sales")
        self.assertContains(response, "First-time purchasers")
        self.assertNotContains(response, "private-a@example.test")
        self.assertNotContains(response, "private-b@example.test")
        self.assertNotContains(response, "buyer-a")
        self.assertNotContains(response, "buyer-b")
