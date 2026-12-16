"""Accurate, staff-facing store analytics built from existing RedCart records."""

from datetime import datetime, time, timedelta

from django.contrib.auth.models import User
from django.db.models import Count, Exists, F, Min, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from .models import DailyVisitor, Order, OrderItem, Product, ProductView, ReturnRequest

PERIOD_DAYS = {"today": 1, "7": 7, "30": 30, "90": 90}

REFUNDED_RETURN_REQUESTS = ReturnRequest.objects.filter(
    order_id=OuterRef("pk"), status="refunded"
)
REVERSED_ORDER_Q = (
    Q(status__in=("cancelled", "refunded"))
    | Q(payment_status="refunded")
    | Q(Exists(REFUNDED_RETURN_REQUESTS))
)
RECORDED_PAID_ORDER_Q = Q(is_paid=True, payment_status="paid") & ~REVERSED_ORDER_Q
NEEDS_RECONCILIATION_Q = (
    Q(is_paid=True, payment_status="unpaid")
    | Q(is_paid=False, payment_status="paid")
) & ~REVERSED_ORDER_Q
UNPAID_ORDER_Q = Q(is_paid=False, payment_status="unpaid") & ~REVERSED_ORDER_Q


def _at_local_midnight(day):
    return timezone.make_aware(datetime.combine(day, time.min), timezone.get_current_timezone())


def _period_bounds(period, now=None):
    """Return equal-duration current and previous windows, both half-open."""
    now = timezone.localtime(now or timezone.now())
    days = PERIOD_DAYS[period]
    today = timezone.localdate(now)
    start_day = today - timedelta(days=days - 1)
    start = _at_local_midnight(start_day)
    end = now
    previous_start = start - timedelta(days=days)
    previous_end = end - timedelta(days=days)
    return start, end, previous_start, previous_end


def _sales_orders(start, end):
    """Qualifying paid orders within a half-open, timezone-aware window."""
    return Order.objects.filter(created_at__gte=start, created_at__lt=end).filter(RECORDED_PAID_ORDER_Q)


def _reconciliation_summary(start, end):
    """Count mismatched payment flags and report their Order.total equivalent."""
    orders = Order.objects.filter(created_at__gte=start, created_at__lt=end).filter(
        NEEDS_RECONCILIATION_Q
    )
    stored_value = orders.aggregate(
        total=Coalesce(
            Sum(
                F("subtotal") + F("shipping_cost") + F("tax")
                + F("insurance_cost") - F("discount"),
                filter=~Q(subtotal=0),
            ),
            Value(0.0),
        )
    )["total"]
    fallback_orders = orders.filter(subtotal=0)
    item_value = OrderItem.objects.filter(order__in=fallback_orders).aggregate(
        total=Coalesce(Sum(F("price") * F("quantity")), Value(0.0))
    )["total"]
    fallback_adjustments = fallback_orders.aggregate(
        total=Coalesce(
            Sum(F("shipping_cost") + F("tax") + F("insurance_cost") - F("discount")),
            Value(0.0),
        )
    )["total"]
    return {
        "count": orders.count(),
        "recorded_order_value": stored_value + item_value + fallback_adjustments,
    }


def _sales_summary(start, end):
    orders = _sales_orders(start, end)
    totals = orders.aggregate(
        paid_orders=Count("id"),
        stored_gross=Coalesce(Sum("subtotal", filter=~Q(subtotal=0)), Value(0.0)),
        discounts=Coalesce(Sum("discount"), Value(0.0)),
    )
    item_gross = OrderItem.objects.filter(order__in=orders.filter(subtotal=0)).aggregate(
        total=Coalesce(Sum(F("price") * F("quantity")), Value(0.0))
    )["total"]
    gross_sales = totals["stored_gross"] + item_gross
    net_sales = gross_sales - totals["discounts"]
    return {
        "paid_orders": totals["paid_orders"],
        "gross_sales": gross_sales,
        "discounts": totals["discounts"],
        "net_sales": net_sales,
        "average_order_value": net_sales / totals["paid_orders"] if totals["paid_orders"] else 0.0,
    }


def _customer_summary(start, end):
    period_customers = _sales_orders(start, end).order_by().values("user_id").distinct()
    first_paid_order = (
        Order.objects.filter(user_id=OuterRef("user_id"))
        .filter(RECORDED_PAID_ORDER_Q)
        .order_by()
        .values("user_id")
        .annotate(first_paid=Min("created_at"))
        .values("first_paid")[:1]
    )
    annotated = period_customers.annotate(first_paid_at=Subquery(first_paid_order))
    return annotated.aggregate(
        purchasing_customers=Count("user_id", distinct=True),
        first_time_purchasers=Count(
            "user_id", filter=Q(first_paid_at__gte=start, first_paid_at__lt=end), distinct=True
        ),
        returning_purchasers=Count("user_id", filter=Q(first_paid_at__lt=start), distinct=True),
    )


def get_store_analytics(period="30", now=None):
    """Build the dashboard context. `period` is one of today, 7, 30 or 90."""
    if period not in PERIOD_DAYS:
        period = "30"

    now = timezone.localtime(now or timezone.now())
    start, end, previous_start, previous_end = _period_bounds(period, now)
    days = PERIOD_DAYS[period]
    local_today = timezone.localdate(now)
    visitors = DailyVisitor.objects

    sales = _sales_summary(start, end)
    previous_sales = _sales_summary(previous_start, previous_end)
    customers = _customer_summary(start, end)
    reconciliation = _reconciliation_summary(start, end)

    def pct_change(current, previous):
        if not previous:
            return None
        return round((current - previous) * 100 / previous, 1)

    visitor_dates = (start.date(), end.date())
    previous_visitor_dates = (previous_start.date(), previous_end.date())

    def visitor_count(bounds):
        first, last = bounds
        return visitors.filter(date__gte=first, date__lte=last).values("visitor_key").distinct().count()

    visitor_total = visitor_count(visitor_dates)
    previous_visitor_total = visitor_count(previous_visitor_dates)

    daily_visitors = dict(
        visitors.filter(date__gte=start.date(), date__lte=local_today)
        .values("date").annotate(total=Count("id")).values_list("date", "total")
    )
    daily_signups = dict(
        User.objects.filter(date_joined__gte=start, date_joined__lt=end)
        .annotate(day=TruncDate("date_joined", tzinfo=timezone.get_current_timezone()))
        .values("day").annotate(total=Count("id")).values_list("day", "total")
    )
    sales_by_day = {}
    qualifying_orders = _sales_orders(start, end)
    stored_sales_by_day = (
        qualifying_orders.exclude(subtotal=0)
        .annotate(day=TruncDate("created_at", tzinfo=timezone.get_current_timezone()))
        .values("day")
        .annotate(
            orders=Count("id"),
            gross_sales=Coalesce(Sum("subtotal"), Value(0.0)),
            discounts=Coalesce(Sum("discount"), Value(0.0)),
        )
    )
    for row in stored_sales_by_day:
        sales_by_day[row["day"]] = {**row, "net_sales": row["gross_sales"] - row["discounts"]}

    fallback_sales_by_day = (
        OrderItem.objects.filter(order__in=qualifying_orders.filter(subtotal=0))
        .annotate(day=TruncDate("order__created_at", tzinfo=timezone.get_current_timezone()))
        .values("day")
        .annotate(gross_sales=Coalesce(Sum(F("price") * F("quantity")), Value(0.0)))
    )
    for row in fallback_sales_by_day:
        daily = sales_by_day.setdefault(row["day"], {"day": row["day"], "orders": 0, "gross_sales": 0.0, "discounts": 0.0, "net_sales": 0.0})
        daily["gross_sales"] += row["gross_sales"]
        daily["net_sales"] += row["gross_sales"]

    fallback_order_counts = {
        row["day"]: row
        for row in qualifying_orders.filter(subtotal=0)
        .annotate(day=TruncDate("created_at", tzinfo=timezone.get_current_timezone()))
        .values("day").annotate(orders=Count("id"), discounts=Coalesce(Sum("discount"), Value(0.0)))
    }
    for day, summary in fallback_order_counts.items():
        sales_by_day[day]["orders"] += summary["orders"]
        sales_by_day[day]["discounts"] += summary["discounts"]
        sales_by_day[day]["net_sales"] -= summary["discounts"]

    chart = []
    for offset in range(days - 1, -1, -1):
        day = local_today - timedelta(days=offset)
        chart.append({
            "date": day,
            "visitors": daily_visitors.get(day, 0),
            "signups": daily_signups.get(day, 0),
            **sales_by_day.get(day, {"orders": 0, "gross_sales": 0, "discounts": 0, "net_sales": 0}),
        })
    max_daily_net_sales = max((row["net_sales"] for row in chart), default=0)
    peak = max_daily_net_sales or 1
    for row in chart:
        row["height"] = round(max(row["net_sales"], 0) * 100 / peak)

    period_orders = Order.objects.filter(created_at__gte=start, created_at__lt=end)
    order_statuses = period_orders.aggregate(
        pending=Count("id", filter=Q(status="pending")),
        confirmed=Count("id", filter=Q(status="confirmed")),
        processing=Count("id", filter=Q(status="processing")),
        shipped=Count("id", filter=Q(status="shipped")),
        delivered=Count("id", filter=Q(status="delivered")),
        cancelled=Count("id", filter=Q(status="cancelled")),
        refunded=Count("id", filter=Q(status="refunded")),
    )
    payment_statuses = period_orders.aggregate(
        unpaid=Count("id", filter=Q(payment_status="unpaid")),
        paid=Count("id", filter=Q(payment_status="paid")),
        refunded=Count("id", filter=Q(payment_status="refunded")),
    )
    order_classification = period_orders.aggregate(
        reversed=Count("id", filter=REVERSED_ORDER_Q),
        recorded_paid=Count("id", filter=RECORDED_PAID_ORDER_Q),
        needs_reconciliation=Count("id", filter=NEEDS_RECONCILIATION_Q),
        unpaid=Count("id", filter=UNPAID_ORDER_Q),
    )

    average_daily_visitors = round(sum(daily_visitors.values()) / days, 1)
    returning_visitors = (
        visitors.filter(date__gte=start.date(), date__lte=local_today)
        .values("visitor_key").annotate(active_days=Count("date", distinct=True))
        .filter(active_days__gt=1).count()
    )

    top_pages = (
        visitors.filter(date__gte=start.date(), date__lte=local_today)
        .values("first_path").annotate(total=Count("id")).order_by("-total")[:6]
    )
    product_views = ProductView.objects.filter(viewed_at__gte=start, viewed_at__lt=end)
    trending_products = (
        product_views.values("product_id", "product__name")
        .annotate(view_count=Count("id")).order_by("-view_count")[:6]
    )

    return {
        "today": local_today,
        "period": period,
        "period_days": days,
        "period_start": start,
        "period_end": end,
        "period_label": "Today so far" if period == "today" else f"Last {days} days",
        "comparison_note": "The current day is incomplete; visitor counts are daily records, so today is compared with the full prior date." if period == "today" else "The current day is still in progress; visitor and signup totals may be partial.",
        "visitor_total": visitor_total,
        "visitor_change": pct_change(visitor_total, previous_visitor_total),
        "all_time_visitors": visitors.values("visitor_key").distinct().count(),
        "average_daily_visitors": average_daily_visitors,
        "returning_visitors": returning_visitors,
        "returning_visitors_pct": round(returning_visitors * 100 / visitor_total) if visitor_total else 0,
        "registered_accounts": User.objects.count(),
        "new_accounts": User.objects.filter(date_joined__gte=start, date_joined__lt=end).count(),
        "chart": chart,
        "max_daily_net_sales": max_daily_net_sales,
        "sales": sales,
        "previous_sales": previous_sales,
        "revenue_change": pct_change(sales["net_sales"], previous_sales["net_sales"]),
        "orders_change": pct_change(sales["paid_orders"], previous_sales["paid_orders"]),
        "customers": customers,
        "orders": order_statuses,
        "payments": payment_statuses,
        "order_classification": order_classification,
        "reconciliation": reconciliation,
        "orders_total": period_orders.count(),
        "total_products": Product.objects.count(),
        "top_pages": top_pages,
        "trending_products": trending_products,
    }
