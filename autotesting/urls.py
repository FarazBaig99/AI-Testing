from django.urls import path

from . import views

urlpatterns = [
    path('', views.automation_start, name='automation_start'),
    path('pick-project/', views.automation_pick_project, name='automation_pick_project'),
    path('ai-settings/', views.ai_settings, name='automation_ai_settings'),
    path('<int:pk>/', views.workspace, name='automation_workspace'),
    path('<int:pk>/enter/', views.automation_enter, name='automation_enter'),
    path('<int:pk>/app-types/', views.automation_app_types, name='automation_app_types'),
    path('<int:pk>/discovery/', views.automation_discovery, name='automation_discovery'),
    path('<int:pk>/mentor/', views.mentor, name='automation_mentor'),
    path('<int:pk>/recommend/', views.recommend, name='automation_recommend'),
    path('<int:pk>/apply-stack/', views.apply_stack, name='automation_apply_stack'),
    path('<int:pk>/architecture/', views.architecture, name='automation_architecture'),
    path('<int:pk>/recorder/', views.recorder_page, name='automation_recorder'),
    path('<int:pk>/recorder/start/', views.recorder_start, name='automation_recorder_start'),
    path('<int:pk>/recorder/<int:session_id>/actions/', views.recorder_actions, name='automation_recorder_actions'),
    path('<int:pk>/recorder/<int:session_id>/stop/', views.recorder_stop, name='automation_recorder_stop'),
    path('<int:pk>/recorder/<int:session_id>/generate/', views.codegen_preview, name='automation_codegen'),
    path('<int:pk>/execution/', views.execution_page, name='automation_execution'),
    path('<int:pk>/execution/start/', views.execution_start, name='automation_execution_start'),
    path('<int:pk>/execution/<int:run_id>/status/', views.execution_status, name='automation_execution_status'),
    path('<int:pk>/studio/', views.code_studio, name='automation_studio'),
    path('<int:pk>/studio/file/', views.ide_file, name='automation_studio_file'),
    path('<int:pk>/studio/file/save/', views.ide_file_save, name='automation_studio_file_save'),
    path('<int:pk>/studio/chat/', views.ide_chat, name='automation_studio_chat'),
]
