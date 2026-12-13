"""
auctions/urls.py — include from config/urls.py with:
    path("", include("auctions.urls")),

Gives /api/... endpoints, /icons/<name>.jpg, /api/schema/ (OpenAPI YAML) and /doc/ (Swagger UI).
"""
from django.urls import path
from drf_spectacular.views import (SpectacularAPIView, SpectacularRedocView,
                                   SpectacularSwaggerView)

from auctions import market_views as mv
from auctions import views
from auctions.category_views import ItemClassTree
from auctions.icons import icon_view

urlpatterns = [
    # Market data
    path("api/houses/", mv.HouseList.as_view()),
    path("api/items/", mv.ItemSearch.as_view()),
    path("api/items/<int:item>/", mv.ItemDetail.as_view()),
    path("api/houses/<int:house>/market/", mv.MarketTable.as_view()),
    path("api/houses/<int:house>/items/<int:item>/history/",
         mv.ItemHistory.as_view()),
    path("api/deals/", mv.DealList.as_view()),
    path("api/item-classes/", ItemClassTree.as_view()),
    # Crafting
    path("api/houses/<int:house>/professions/", views.ProfessionList.as_view()),
    path("api/houses/<int:house>/professions/<int:prof>/crafts/",
         views.ProfessionCrafts.as_view()),
    path("api/houses/<int:house>/recipes/<int:recipe>/tree/",
         views.RecipeTree.as_view()),
    # Icons (not part of the OpenAPI schema)
    path("icons/<str:name>.jpg", icon_view, name="icon"),
    # Documentation
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("doc/", SpectacularSwaggerView.as_view(url_name="schema"), name="doc"),
    path("doc/redoc/", SpectacularRedocView.as_view(url_name="schema"), name="redoc"),
    path("api/item-classes", ItemClassTree.as_view())
]
