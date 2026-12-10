"""
auctions/urls.py — include from config/urls.py with:
    path("api/", include("auctions.urls")),
"""
from django.urls import path

from auctions import views

urlpatterns = [
    path("houses/<int:house>/professions/", views.ProfessionList.as_view()),
    path("houses/<int:house>/professions/<int:prof>/crafts/",
         views.ProfessionCrafts.as_view()),
    path("houses/<int:house>/recipes/<int:recipe>/tree/",
         views.RecipeTree.as_view()),
]
