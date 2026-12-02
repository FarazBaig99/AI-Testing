from django.urls import path

from . import views

urlpatterns = [
    path('config/', views.db_config, name='db_config'),
    path('config/test/', views.db_test, name='db_test'),
    path('config/<int:conn_id>/delete/', views.db_delete, name='db_delete'),
]
