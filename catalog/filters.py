import django_filters as df
from rest_framework.filters import OrderingFilter

from .models import Product, ProductStock


class StableOrderingFilter(OrderingFilter):
    """Appends `pk` as a tie-breaker. Without it, rows that tie on the
    requested field (e.g. most products have `ratings_count` 0) have no
    defined order, so they can be skipped or repeated between pages."""

    def filter_queryset(self, request, queryset, view):
        ordering = self.get_ordering(request, queryset, view) or queryset.model._meta.ordering
        return queryset.order_by(*ordering, "pk")


class ProductStockFilter(df.FilterSet):
    """Backs the admin Inventory screen's category tabs + stock-state chips.
    `state` filters against `computed_state`, an annotation the view adds
    (see `ProductStockViewSet.get_queryset`) since `ProductStock.state` is a
    Python property, not a real column — can't filter/order the DB query on
    it otherwise."""

    category = df.CharFilter(field_name="product__category__key")
    state = df.ChoiceFilter(field_name="computed_state", choices=ProductStock.State.choices)

    class Meta:
        model = ProductStock
        fields = ["category", "state", "product"]


class ProductFilter(df.FilterSet):
    """Matches the customer app's browse filters (`basket_selectors.dart`
    `visibleListProducts`): category/subcategory by key/name (not numeric
    id, since that's how the Flutter state stores them), a price `band`,
    and an explicit min/max price range for anything finer-grained."""

    category = df.CharFilter(field_name="category__key")
    subcategory = df.CharFilter(field_name="subcategory__name")
    band = df.CharFilter(method="filter_band")
    min_price = df.NumberFilter(field_name="price", lookup_expr="gte")
    max_price = df.NumberFilter(field_name="price", lookup_expr="lte")

    class Meta:
        model = Product
        fields = [
            "category", "subcategory", "band", "min_price", "max_price", "brand",
            "is_out_of_stock", "is_active",
        ]

    def filter_band(self, queryset, name, value):
        if value == "low":
            return queryset.filter(price__lt=50)
        if value == "mid":
            return queryset.filter(price__gte=50, price__lte=200)
        if value == "high":
            return queryset.filter(price__gt=200)
        return queryset
