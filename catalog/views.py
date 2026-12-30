from django.db.models import Case, CharField, Count, F, Q, Sum, Value, When
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import filters, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.helper.cloudinary_service import upload_image as cloudinary_upload_image
from core.mixins import ReadAfterWriteMixin
from core.permissions import IsAdminRole, IsAdminRoleOrReadOnly, IsOwnerOrAdmin

from .filters import ProductFilter, ProductStockFilter, StableOrderingFilter
from .models import Category, GstRate, Product, ProductImage, ProductReview, ProductStock, Subcategory
from .serializers import (
    CategorySerializer,
    GstRateSerializer,
    ProductDetailSerializer,
    ProductImageSerializer,
    ProductListSerializer,
    ProductReviewSerializer,
    ProductStockAdjustSerializer,
    ProductStockSerializer,
    ProductWriteSerializer,
    SubcategorySerializer,
)


@extend_schema(tags=["Catalog - Categories"])
class CategoryViewSet(viewsets.ModelViewSet):
    """Public read (home/category screens); admin-only write (category management)."""

    queryset = Category.objects.prefetch_related("subcategories", "products")
    serializer_class = CategorySerializer
    permission_classes = [IsAdminRoleOrReadOnly]
    lookup_field = "key"
    filter_backends = [filters.SearchFilter]
    search_fields = ["name", "key"]

    def destroy(self, request, *args, **kwargs):
        # Product.category is PROTECT, so a hard delete with products still
        # attached raised ProtectedError and returned a 500.
        category = self.get_object()
        if category.products.exists():
            from rest_framework.exceptions import ValidationError

            raise ValidationError(
                {"detail": "This category still has products. Delete them or move them to another category first."}
            )
        if Product.all_objects.filter(category=category).exists():
            # Only soft-deleted (previously ordered) products remain, and
            # they still PROTECT the row: soft-delete too, freeing the key.
            suffix = f"-del{category.pk}"
            category.key = f"{category.key[: 50 - len(suffix)]}{suffix}"
            category.is_delete = True
            category.is_active = False
            category.save(update_fields=["key", "is_delete", "is_active", "updated_at"])
        else:
            category.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(tags=["Catalog - GST rates"])
class GstRateViewSet(viewsets.ModelViewSet):
    """Admin-defined CGST/SGST rates (created from the GST reports screen,
    picked per product). Public read so any client can show the breakdown;
    admin-only write. A rate still used by products can't be deleted."""

    queryset = GstRate.objects.all()
    serializer_class = GstRateSerializer
    permission_classes = [IsAdminRoleOrReadOnly]
    pagination_class = None

    def destroy(self, request, *args, **kwargs):
        rate = self.get_object()
        if rate.products.exists():
            from rest_framework.exceptions import ValidationError

            raise ValidationError({"detail": "This GST rate is used by products. Move them to another rate first."})
        rate.soft_delete()
        from rest_framework import status
        from rest_framework.response import Response

        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(tags=["Catalog - Categories"])
class SubcategoryViewSet(viewsets.ModelViewSet):
    queryset = Subcategory.objects.select_related("category")
    serializer_class = SubcategorySerializer
    permission_classes = [IsAdminRoleOrReadOnly]
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ["category"]


@extend_schema(
    tags=["Catalog - Products"],
    summary="Upload an image to Cloudinary",
    description="Admin-only. Uploads `file` (multipart) straight to Cloudinary and "
    "returns its `secure_url` — pass that back as `main_image_url` / "
    "`ProductImage.image_url`, or use the per-product/`product-images` "
    "shortcuts below which do the save for you.",
)
class ImageUploadView(APIView):
    permission_classes = [IsAdminRole]
    parser_classes = [MultiPartParser]

    def post(self, request):
        file = request.FILES.get("file")
        if not file:
            return Response({"detail": "No file provided."}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"url": cloudinary_upload_image(file)})


@extend_schema(tags=["Catalog - Products"])
class ProductViewSet(ReadAfterWriteMixin, viewsets.ModelViewSet):
    """
    Public read (browse/search/PDP); admin-only write (products/add-product
    screens). List/retrieve use lighter/heavier serializers respectively —
    matches `BasketProduct` (list) vs the PDP's extra description/images/
    reviews fields. `create`/`update` accept the narrower
    `ProductWriteSerializer` shape but respond with `ProductDetailSerializer`
    (see `ReadAfterWriteMixin`), so callers always get `cat`/`discount_pct`/
    etc. back — not just the plain FK ids they posted.
    """

    queryset = Product.objects.select_related("category", "subcategory", "gst_rate").prefetch_related("images", "reviews")
    permission_classes = [IsAdminRoleOrReadOnly]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, StableOrderingFilter]
    filterset_class = ProductFilter
    search_fields = ["name", "brand", "sku"]
    ordering_fields = ["price", "ratings_count", "name", "created_at"]
    read_serializer_class = ProductDetailSerializer

    def perform_create(self, serializer):
        # Every product needs a stock row to show up on the Inventory
        # screen at all — there's no separate "add stock entry" UI, so a
        # product silently invisible to Inventory (and thus never
        # adjustable) isn't a state we want reachable from "Add product".
        # `initial_stock` (default 0) lets the admin set an opening
        # quantity right here instead of a separate Inventory trip.
        initial_stock = serializer.validated_data.get("initial_stock") or 0
        product = serializer.save()
        ProductStock.objects.create(product=product, on_hand=initial_stock)

    def destroy(self, request, *args, **kwargs):
        # OrderItem.product is PROTECT, so hard-deleting a product that was
        # ever ordered raised ProtectedError (500) and the admin's Delete
        # button did nothing. Products with order history are soft-deleted
        # instead (hidden everywhere, past orders/invoices keep working);
        # never-ordered products are removed outright.
        product = self.get_object()
        if product.order_items.exists():
            # Free the unique SKU so a new product can reuse it.
            suffix = f"~del{product.pk}"
            product.sku = f"{product.sku[: 30 - len(suffix)]}{suffix}"
            product.is_delete = True
            product.is_active = False
            product.save(update_fields=["sku", "is_delete", "is_active", "updated_at"])
        else:
            product.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def get_serializer_class(self):
        if self.action == "retrieve":
            return ProductDetailSerializer
        if self.action in ("create", "update", "partial_update"):
            return ProductWriteSerializer
        return ProductListSerializer

    def get_queryset(self):
        """Paused products (is_active=False) stay visible/editable to admins
        (so the Live/Pause toggle can be switched back), but drop out of
        every customer-facing list/search/PDP request."""
        qs = super().get_queryset()
        if not IsAdminRole().has_permission(self.request, self):
            qs = qs.filter(is_active=True)
        return qs

    @extend_schema(
        summary="Search products",
        description="Same as `?search=<query>`, kept as its own path to match "
        "the customer app's `search_view` 1:1 (top-8 results, name/brand/sub match).",
    )
    @action(detail=False, methods=["get"], permission_classes=[AllowAny])
    def search(self, request):
        query = request.query_params.get("q", "").strip()
        if not query:
            return Response([])
        qs = self.filter_queryset(self.get_queryset()).filter(name__icontains=query)[:8]
        return Response(ProductListSerializer(qs, many=True).data)

    @extend_schema(
        summary="Upload the product's main image",
        description="Admin-only. Uploads `file` (multipart) to Cloudinary and saves "
        "the returned secure_url as `main_image_url` on this product.",
        responses=ProductDetailSerializer,
    )
    @action(detail=True, methods=["post"], permission_classes=[IsAdminRole], parser_classes=[MultiPartParser])
    def upload_image(self, request, pk=None):
        product = self.get_object()
        file = request.FILES.get("file")
        if not file:
            return Response({"detail": "No file provided."}, status=status.HTTP_400_BAD_REQUEST)
        product.main_image_url = cloudinary_upload_image(file)
        product.save(update_fields=["main_image_url", "updated_at"])
        return Response(ProductDetailSerializer(product, context=self.get_serializer_context()).data)


@extend_schema(tags=["Catalog - Products"])
class ProductImageViewSet(viewsets.ModelViewSet):
    """Supports two ways to attach an image: POST JSON with `image_url`
    (already-hosted image), or POST multipart with `file` (uploaded to
    Cloudinary here, then saved as `image_url`)."""

    queryset = ProductImage.objects.all()
    serializer_class = ProductImageSerializer
    permission_classes = [IsAdminRole]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ["product"]

    def create(self, request, *args, **kwargs):
        file = request.FILES.get("file")
        if not file:
            return super().create(request, *args, **kwargs)
        data = request.data.copy()
        data["image_url"] = cloudinary_upload_image(file)
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)


@extend_schema(tags=["Catalog - Reviews"])
class ProductReviewViewSet(viewsets.ModelViewSet):
    """Anyone can read a product's reviews; any authenticated customer can
    post one (one review per product per user, enforced by the model's
    `unique_together`); only its own author (or an admin) can edit/delete
    it — see `IsOwnerOrAdmin`. Saving/deleting a review recalculates the
    product's `rating`/`ratings_count` (see `Product.recalculate_rating`,
    called from `ProductReview.save`/`delete`)."""

    queryset = ProductReview.objects.select_related("user")
    serializer_class = ProductReviewSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ["product"]

    def get_permissions(self):
        if self.action in ("list", "retrieve"):
            return [AllowAny()]
        if self.action == "create":
            return [IsAuthenticated()]
        return [IsAuthenticated(), IsOwnerOrAdmin()]

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)


@extend_schema(tags=["Catalog - Inventory"])
class ProductStockViewSet(viewsets.ModelViewSet):
    """Admin-only: the Inventory screen's stock table (category tabs,
    stock-state chips, search, paginated) + the +/- adjust control
    (`incAdjust`/`decAdjust` in the Flutter cubit, done server-side here
    instead of as a client-only draft delta)."""

    serializer_class = ProductStockSerializer
    permission_classes = [IsAdminRole]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, StableOrderingFilter]
    filterset_class = ProductStockFilter
    search_fields = ["product__name", "product__sku", "product__brand"]
    ordering_fields = ["on_hand", "reorder_level", "updated_at", "product__name"]
    ordering = ["product__name"]

    def get_queryset(self):
        return ProductStock.objects.filter(product__is_delete=False).select_related("product", "product__category").annotate(
            computed_state=Case(
                When(on_hand__lte=0, then=Value(ProductStock.State.OUT)),
                When(on_hand__lt=F("reorder_level"), then=Value(ProductStock.State.LOW)),
                default=Value(ProductStock.State.HEALTHY),
                output_field=CharField(),
            )
        )

    @extend_schema(
        summary="Inventory health summary",
        description="Counts/totals across *every* stock row, ignoring category/state/search "
        "filters and pagination — the Inventory screen's 4 stat cards need the true totals, "
        "not just whatever page/filter is currently showing in the table below them.",
        responses={200: OpenApiResponse(description="{tracked, below_reorder, out_of_stock, on_hand_total}")},
    )
    @action(detail=False, methods=["get"])
    def summary(self, request):
        agg = self.get_queryset().aggregate(
            tracked=Count("id"),
            below_reorder=Count("id", filter=Q(computed_state=ProductStock.State.LOW)),
            out_of_stock=Count("id", filter=Q(computed_state=ProductStock.State.OUT)),
            on_hand_total=Sum("on_hand"),
        )
        return Response(
            {
                "tracked": agg["tracked"],
                "below_reorder": agg["below_reorder"],
                "out_of_stock": agg["out_of_stock"],
                "on_hand_total": agg["on_hand_total"] or 0,
            }
        )

    @extend_schema(request=ProductStockAdjustSerializer, responses=ProductStockSerializer)
    @action(detail=True, methods=["post"])
    def adjust(self, request, pk=None):
        stock = self.get_object()
        serializer = ProductStockAdjustSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        stock.on_hand = max(0, stock.on_hand + serializer.validated_data["delta"])
        stock.save(update_fields=["on_hand", "updated_at"])
        return Response(ProductStockSerializer(stock).data)
