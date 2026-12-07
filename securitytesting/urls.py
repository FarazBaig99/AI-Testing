from django.urls import path

from . import views

urlpatterns = [
    path('', views.overview, name='sec_overview'),
    path('findings/', views.findings, name='sec_findings'),
    path('findings/save/', views.finding_save, name='sec_finding_save'),
    path('findings/<int:pk>/', views.finding_detail, name='sec_finding'),
    path('findings/<int:pk>/move/', views.finding_move, name='sec_finding_move'),
    path('findings/<int:pk>/retest/', views.finding_retest, name='sec_finding_retest'),
    path('findings/<int:pk>/evidence/', views.finding_evidence, name='sec_finding_evidence'),
    path('findings/<int:pk>/delete/', views.finding_delete, name='sec_finding_delete'),
    path('links/', views.links, name='sec_links'),
    path('links/start/', views.link_start, name='sec_link_start'),
    path('links/<int:pk>/', views.link_scan, name='sec_link_scan'),
    path('links/<int:pk>/stop/', views.link_stop, name='sec_link_stop'),
    path('links/<int:pk>/delete/', views.link_delete, name='sec_link_delete'),
    path('scanners/', views.scanners, name='sec_scanners'),
    path('scanners/start/', views.scan_start, name='sec_scan_start'),
    path('scanners/<int:pk>/', views.scan_detail, name='sec_scan'),
    path('scanners/<int:pk>/stop/', views.scan_stop, name='sec_scan_stop'),
    path('scanners/<int:pk>/delete/', views.scan_delete, name='sec_scan_delete'),
    path('repeater/', views.repeater, name='sec_repeater'),
    path('repeater/send/', views.repeater_send, name='sec_repeater_send'),
    path('repeater/<int:pk>/delete/', views.repeater_delete, name='sec_repeater_delete'),
    path('settings/', views.config, name='sec_config'),
    path('settings/save/', views.config_save, name='sec_config_save'),
    path('targets/<int:pk>/authorize/', views.target_authorize, name='sec_target_authorize'),
    path('planning/<str:key>/', views.entity_list, name='sec_entity'),
    path('planning/<str:key>/save/', views.entity_save, name='sec_entity_save'),
    path('planning/<str:key>/<int:pk>/json/', views.entity_json, name='sec_entity_json'),
    path('planning/<str:key>/<int:pk>/delete/', views.entity_delete, name='sec_entity_delete'),
]
