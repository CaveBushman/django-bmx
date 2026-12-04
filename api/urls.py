"""Verzované REST API pro mobilní aplikaci.

Všechny cesty jsou pod ``/api/v1/`` a namespace ``api``. Endpointy zde pouze
mapují view; autorizace a doménová validace patří do příslušného modulu v
``api.views`` nebo do sdílené doménové služby.
"""

from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView
from rest_framework.permissions import IsAdminUser
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from api import views
from api.mcp_server import mcp_view

app_name = "api"  # primární namespace pro reverse("api:...")

urlpatterns = [
    # Auth
    path("auth/login/", views.LoginAPIView.as_view(), name="login"),
    path("auth/logout/", views.LogoutAPIView.as_view(), name="logout"),
    path("auth/token/refresh/", TokenRefreshView.as_view(), name="token-refresh"),
    path("auth/me/", views.MeAPIView.as_view(), name="me"),
    path("auth/password/change/", views.PasswordChangeAPIView.as_view(), name="password-change"),
    path("auth/avatar-request/", views.AvatarRequestAPIView.as_view(), name="avatar-request"),
    path("auth/register/", views.RegisterAPIView.as_view(), name="register"),
    path("auth/fcm-token/", views.FcmTokenAPIView.as_view(), name="fcm-token"),
    path("auth/activation/resend/", views.ActivationResendAPIView.as_view(), name="activation-resend"),
    path("auth/password/reset/", views.PasswordResetRequestAPIView.as_view(), name="password-reset"),
    path("auth/password/reset/confirm/", views.PasswordResetConfirmAPIView.as_view(), name="password-reset-confirm"),
    path("credit/topup/", views.CreditTopUpAPIView.as_view(), name="credit-topup"),

    # Riders
    path("riders/", views.RiderList.as_view(), name="rider-list"),
    path("riders/<int:uci_id>/results/", views.RiderResultsAPIView.as_view(), name="rider-results"),
    path("riders/<int:uci_id>/license/", views.RiderLicenseAPIView.as_view(), name="rider-license"),
    path("riders/<int:uci_id>/", views.RiderDetail.as_view(), name="rider-detail"),
    path("riders/new/", views.RiderNewAPIView.as_view(), name="rider-new"),
    path("riders/admin/<int:uci_id>/", views.RiderAdminAPIView.as_view(), name="rider-admin"),

    # Plate request
    path("riders/plate-request/", views.PlateRequestAPIView.as_view(), name="plate-request"),
    path("riders/plate-request/lookup/", views.PlateRequestLookupAPIView.as_view(), name="plate-request-lookup"),
    path("riders/plate-request/free-plates/", views.PlateRequestFreePlatesAPIView.as_view(), name="plate-request-free-plates"),

    # Foreign riders
    path("foreignriders/", views.ForeignRiderList.as_view(), name="foreignrider-list"),
    path("foreignriders/<int:uci_id>/", views.ForeignRiderDetail.as_view(), name="foreignrider-detail"),

    # Clubs / Teams (alias používaný mobilní aplikací)
    path("clubs/", views.ClubList.as_view(), name="club-list"),
    path("clubs/<int:pk>/", views.ClubDetail.as_view(), name="club-detail"),
    path("teams/", views.ClubList.as_view(), name="team-list"),

    # Events
    path("events/", views.EventList.as_view(), name="event-list"),
    path("events/<int:pk>/", views.EventPublicDetailAPIView.as_view(), name="event-detail"),
    path("events/<int:pk>/admin/", views.EventDetail.as_view(), name="event-detail-admin"),
    path("events/<int:pk>/results/", views.EventResultsAPIView.as_view(), name="event-results"),
    path("events/<int:pk>/entry-riders/", views.EventEntryRidersAPIView.as_view(), name="event-entry-riders"),
    path("events/<int:pk>/entry-info/", views.EventEntryInfoAPIView.as_view(), name="event-entry-info"),
    path("events/<int:pk>/enter/", views.EventEnterAPIView.as_view(), name="event-enter"),

    # BMX Event Control — import přihlášených jezdců (Basic auth údaji organizace)
    path("event-control/ping/", views.EventControlPingAPIView.as_view(), name="event-control-ping"),
    path("event-control/events/<uuid:event_code>/", views.EventControlEventAPIView.as_view(), name="event-control-event"),
    path("event-control/events/<uuid:event_code>/entries/", views.EventControlEntriesAPIView.as_view(), name="event-control-entries"),
    # Master data pro centrální databázi Event Control Admin (centrální údaje ze settings)
    path("event-control/riders/", views.EventControlRidersAPIView.as_view(), name="event-control-riders"),
    path("event-control/clubs/", views.EventControlClubsAPIView.as_view(), name="event-control-clubs"),

    # News
    path("news/", views.NewsListAPIView.as_view(), name="news-list"),

    # Entries — moje přihlášky + storno
    path("entries/my/", views.MyEntriesAPIView.as_view(), name="my-entries"),
    path("entries/<int:pk>/cancel/", views.EntryCancelAPIView.as_view(), name="entry-cancel"),

    # Foreign rider entries
    path("events/<int:pk>/foreign-entry-info/", views.ForeignEventEntryInfoAPIView.as_view(), name="foreign-entry-info"),
    path("events/<int:pk>/foreign-enter/", views.ForeignEventEnterAPIView.as_view(), name="foreign-enter"),
    path("entries/foreign/<int:pk>/cancel/", views.ForeignEntryCancelAPIView.as_view(), name="foreign-entry-cancel"),

    # Entries (admin)
    path("entry/<str:transaction_id>/", views.EntryAdminAPIView.as_view(), name="entry-admin"),

    # E-shop — catalogue
    path("eshop/categories/", views.EshopCategoryListAPIView.as_view(), name="eshop-category-list"),
    path("eshop/products/", views.EshopProductListAPIView.as_view(), name="eshop-product-list"),
    path("eshop/products/<slug:slug>/", views.EshopProductDetailAPIView.as_view(), name="eshop-product-detail"),

    # E-shop — cart (session-based)
    path("eshop/cart/", views.EshopCartAPIView.as_view(), name="eshop-cart"),
    path("eshop/cart/<int:variant_id>/", views.EshopCartItemAPIView.as_view(), name="eshop-cart-item"),

    # E-shop — checkout & orders
    path("eshop/checkout/", views.EshopCheckoutAPIView.as_view(), name="eshop-checkout"),
    path("eshop/orders/", views.EshopOrderListAPIView.as_view(), name="eshop-order-list"),
    path("eshop/orders/<int:pk>/", views.EshopOrderDetailAPIView.as_view(), name="eshop-order-detail"),
    path("eshop/orders/<int:pk>/cancel/", views.EshopOrderCancelAPIView.as_view(), name="eshop-order-cancel"),

    # Ranking
    path("ranking/categories/", views.RankingCategoryListAPIView.as_view(), name="ranking-category-list"),
    path("ranking/", views.RankingAPIView.as_view(), name="ranking"),

    # Stabilní feed výsledků pro mobilní aplikaci a externí konzumenty
    path("results/feed/", views.ResultListAPIView.as_view(), name="v1-result-list"),
    path("events/<int:pk>/results/feed/", views.ResultListAPIView.as_view(), name="v1-event-results"),

    # Mobilní aplikace – předplatné
    path("subscriptions/mobile/", views.MobileAppSubscriptionAPIView.as_view(), name="mobile-subscription"),
    path("subscriptions/mobile/resume/", views.MobileAppSubscriptionResumeAPIView.as_view(), name="mobile-subscription-resume"),

    # Promo kódy
    path("promo-codes/validate/", views.PromoCodeValidateAPIView.as_view(), name="promo-code-validate"),
    path("promo-codes/generate/", views.PromoCodeGenerateAPIView.as_view(), name="promo-code-generate"),

    # Fulltextové hledání
    path("search/", views.GlobalSearchAPIView.as_view(), name="search"),

    # MCP server (Model Context Protocol) — viz docs/MCP.md
    path("mcp/", mcp_view, name="mcp"),

    # OpenAPI schema + Swagger UI — pouze pro adminy
    path("schema/", SpectacularAPIView.as_view(permission_classes=[IsAdminUser]), name="schema"),
    path("schema/swagger/", SpectacularSwaggerView.as_view(url_name="api:schema", permission_classes=[IsAdminUser]), name="swagger"),
]
