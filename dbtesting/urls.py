from django.urls import path

from . import views, views_audit, views_qm, views_quality, views_studio

urlpatterns = [
    path('', views_studio.studio_home, name='db_studio'),
    path('studio/data/', views_studio.studio_data, name='db_studio_data'),
    path('studio/run/', views_studio.studio_run, name='db_studio_run'),
    path('studio/explain/', views_studio.studio_explain, name='db_studio_explain'),
    path('studio/export/', views_studio.studio_export, name='db_studio_export'),
    path('studio/connection-password/', views_studio.connection_password, name='db_connection_password'),
    path('studio/schema/<int:conn_id>/', views_studio.schema_data, name='db_schema'),
    path('studio/explorer/<int:conn_id>/definition/', views_studio.explorer_definition, name='db_explorer_definition'),
    path('studio/explorer/<int:conn_id>/<str:category>/', views_studio.explorer_list, name='db_explorer_list'),
    path('studio/steps/save/', views_studio.step_save, name='db_step_save'),
    path('studio/steps/reorder/', views_studio.step_reorder, name='db_step_reorder'),
    path('studio/steps/<int:step_id>/delete/', views_studio.step_delete, name='db_step_delete'),
    path('manager/', views_qm.qm_home, name='db_manager'),
    path('manager/data/', views_qm.qm_data, name='db_manager_data'),
    path('manager/start/', views_qm.qm_start, name='db_manager_start'),
    path('manager/<int:session_id>/timeline/', views_qm.qm_timeline, name='db_manager_timeline'),
    path('manager/<int:session_id>/stop/', views_qm.qm_stop, name='db_manager_stop'),
    path('manager/<int:session_id>/delete/', views_qm.qm_delete, name='db_manager_delete'),
    path('quality/', views_quality.quality_home, name='db_quality'),
    path('quality/data/', views_quality.quality_data, name='db_quality_data'),
    path('quality/save/', views_quality.quality_save, name='db_quality_save'),
    path('quality/<int:rule_id>/run/', views_quality.quality_run, name='db_quality_run'),
    path('quality/<int:rule_id>/delete/', views_quality.quality_delete, name='db_quality_delete'),
    path('audit/', views_audit.audit_home, name='db_audit'),
    path('config/', views.db_config, name='db_config'),
    path('config/test/', views.db_test, name='db_test'),
    path('config/<int:conn_id>/delete/', views.db_delete, name='db_delete'),
]
