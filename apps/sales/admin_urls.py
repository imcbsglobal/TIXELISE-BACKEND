from django.urls import path

from .admin_views import (
    AdminSaleBatchDetailView,
    AdminSaleBatchListView,
    AdminSaleDetailView,
    AdminSaleListView,
)

urlpatterns = [
    path("sales/", AdminSaleListView.as_view(), name="admin-sales"),
    path("sales/<int:pk>/", AdminSaleDetailView.as_view(), name="admin-sale-detail"),
    path("batches/", AdminSaleBatchListView.as_view(), name="admin-batches"),
    path("batches/<int:pk>/", AdminSaleBatchDetailView.as_view(), name="admin-batch-detail"),
]
