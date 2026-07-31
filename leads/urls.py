from django.urls import path

from . import views


app_name = "leads"

urlpatterns = [
    path("", views.lead_list, name="list"),
    path("launch/", views.launch_page, name="launch"),
    path("map/", views.map_page, name="map"),
    path("run/", views.run_parser, name="run_parser"),
    path("run/<int:pk>/status/", views.run_status, name="run_status"),
    path("lead/<int:pk>/", views.lead_detail, name="detail"),
    path("lead/<int:pk>/update/", views.update_lead, name="update"),
    path("lead/<int:pk>/delete/", views.delete_lead, name="delete"),
]
