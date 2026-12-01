from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db.models import Count, DecimalField, F, Sum, Value
from django.db.models.functions import Coalesce
from rest_framework import generics
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated

from apps.core.permissions import IsTenantAdmin

from .models import Sale, SaleBatch
from .serializers import SaleBatchDetailSerializer, SaleBatchSerializer, SaleSerializer


def _day_start(tenant, raw, field):
    """Midnight of `raw` in the tenant's timezone; kept aware so UTC rows match."""
    try:
        day = datetime.strptime(raw, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ValidationError({field: "must be YYYY-MM-DD."})
    return datetime.combine(day, time.min, tzinfo=ZoneInfo(tenant.timezone or "UTC"))


MONEY = DecimalField(max_digits=12, decimal_places=2)


def _annotated_batches():
    return SaleBatch.objects.select_related("actor").annotate(
        sales_count=Count("sales", distinct=True),
        ticket_count=Count("sales__tickets", distinct=True),
        gross_total=Coalesce(Sum("sales__gross_total"), Value(Decimal("0.00")), output_field=MONEY),
        tax_total=Coalesce(Sum("sales__tax_total"), Value(Decimal("0.00")), output_field=MONEY),
        total_payable=Coalesce(
            Sum(F("sales__gross_total") + F("sales__tax_total") - F("sales__refund_total")),
            Value(Decimal("0.00")),
            output_field=MONEY,
        ),
    )


class AdminSaleListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, IsTenantAdmin]
    serializer_class = SaleSerializer

    def get_queryset(self):
        qs = Sale.objects.select_related("event", "staff", "agent").prefetch_related(
            "items__category", "tickets"
        )
        params = self.request.query_params
        if params.get("event"):
            qs = qs.filter(event_id=params["event"])
        if params.get("staff"):
            qs = qs.filter(staff_id=params["staff"])
        if params.get("agent"):
            qs = qs.filter(agent_id=params["agent"])
        if params.get("status"):
            qs = qs.filter(status=params["status"])
        if params.get("source"):
            qs = qs.filter(source=params["source"])
        if params.get("sale_reference"):
            qs = qs.filter(sale_reference=params["sale_reference"])
        if params.get("date_from"):
            qs = qs.filter(
                created_at__gte=_day_start(
                    self.request.tenant_obj, params["date_from"], "date_from"
                )
            )
        if params.get("date_to"):
            qs = qs.filter(
                created_at__lt=_day_start(
                    self.request.tenant_obj, params["date_to"], "date_to"
                )
                + timedelta(days=1)
            )
        return qs


class AdminSaleDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAuthenticated, IsTenantAdmin]
    serializer_class = SaleSerializer

    def get_queryset(self):
        return Sale.objects.select_related("event", "staff", "agent").prefetch_related(
            "items__category", "tickets"
        )


class AdminSaleBatchListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, IsTenantAdmin]
    serializer_class = SaleBatchSerializer

    def get_queryset(self):
        qs = _annotated_batches()
        params = self.request.query_params
        if params.get("source"):
            qs = qs.filter(source=params["source"])
        if params.get("status"):
            qs = qs.filter(status=params["status"])
        if params.get("reference"):
            qs = qs.filter(reference__icontains=params["reference"])
        if params.get("actor"):
            qs = qs.filter(actor_id=params["actor"])
        if params.get("date_from"):
            qs = qs.filter(
                created_at__gte=_day_start(
                    self.request.tenant_obj, params["date_from"], "date_from"
                )
            )
        if params.get("date_to"):
            qs = qs.filter(
                created_at__lt=_day_start(
                    self.request.tenant_obj, params["date_to"], "date_to"
                )
                + timedelta(days=1)
            )
        return qs.order_by("-created_at", "-id")


class AdminSaleBatchDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAuthenticated, IsTenantAdmin]
    serializer_class = SaleBatchDetailSerializer

    def get_queryset(self):
        return _annotated_batches().prefetch_related(
            "sales__event",
            "sales__staff",
            "sales__agent",
            "sales__batch",
            "sales__items__category",
            "sales__tickets__event",
            "sales__tickets__staff",
            "sales__tickets__category",
        )
