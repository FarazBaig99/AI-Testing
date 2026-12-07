from django.urls import path

from . import views

urlpatterns = [
    path('', views.dashboard, name='perf_dashboard'),
    path('quick/', views.quick, name='perf_quick'),
    path('quick/stages/', views.quick_stages, name='perf_quick_stages'),
    path('quick/save/', views.quick_save, name='perf_quick_save'),
    path('quick/<int:plan_id>/delete/', views.quick_delete, name='perf_quick_delete'),
    path('quick/<int:plan_id>/run/', views.run_start, name='perf_run_start'),
    path('runs/', views.runs, name='perf_runs'),
    path('runs/<int:run_id>/', views.run_detail, name='perf_run'),
    path('runs/<int:run_id>/status/', views.run_status, name='perf_run_status'),
    path('runs/<int:run_id>/stop/', views.run_stop, name='perf_run_stop'),
    path('targets/', views.targets, name='perf_targets'),
    path('targets/save/', views.target_save, name='perf_target_save'),
    path('targets/<int:target_id>/approve/', views.target_approve, name='perf_target_approve'),
    path('targets/<int:target_id>/delete/', views.target_delete, name='perf_target_delete'),
    path('subjects/get/', views.subject_get, name='perf_subject_get'),
    path('subjects/<int:subject_id>/delete/', views.subject_delete, name='perf_subject_delete'),
    path('subjects/<int:subject_id>/load/', views.subject_load, name='perf_subject_load'),
    path('subjects/<int:subject_id>/run/', views.subject_run, name='perf_subject_run'),
    path('workloads/', views.workloads, name='perf_workloads'),
    path('workloads/save/', views.workload_save, name='perf_workload_save'),
    path('workloads/<int:workload_id>/delete/', views.workload_delete, name='perf_workload_delete'),
    path('scenarios/', views.scenario_list, name='perf_scenarios'),
    path('scenarios/save/', views.scenario_save, name='perf_scenario_save'),
    path('scenarios/<int:scenario_id>/delete/', views.scenario_delete, name='perf_scenario_delete'),
]
