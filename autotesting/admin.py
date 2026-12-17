from django.contrib import admin

from .models import (AISettings, AppConfig, ArchitectureDecision, AssistantMessage, AutomationWorkspace,
                     ExecutionResult, ExecutionRun, Lesson, MentorMessage, MentorProgress, RecordedAction,
                     RecordedSession, RepoElement, RepoLocator, RepoPage, RepoRun, RepoStepResult, RepoTestCase,
                     RepoTestStep, ScanFinding, ScanSession)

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
admin.site.register(RepoPage)
admin.site.register(RepoElement)
admin.site.register(RepoLocator)
admin.site.register(ScanSession)
admin.site.register(ScanFinding)
admin.site.register(RepoTestCase)
admin.site.register(RepoTestStep)
admin.site.register(RepoRun)
admin.site.register(RepoStepResult)
admin.site.register(AppConfig)
