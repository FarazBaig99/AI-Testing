from django.contrib import admin

from .models import (AISettings, ArchitectureDecision, AssistantMessage, AutomationWorkspace, ExecutionResult,
                     ExecutionRun, Lesson, MentorMessage, MentorProgress, RecordedAction, RecordedSession)

admin.site.register(AISettings)
admin.site.register(AssistantMessage)
admin.site.register(AutomationWorkspace)
admin.site.register(ArchitectureDecision)
admin.site.register(MentorMessage)
admin.site.register(Lesson)
admin.site.register(MentorProgress)
admin.site.register(RecordedSession)
admin.site.register(RecordedAction)
admin.site.register(ExecutionRun)
admin.site.register(ExecutionResult)
