from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path
from django.views.generic import RedirectView

urlpatterns = [
    path('admin/', admin.site.urls),
    path('accounts/', include('accounts.urls')),
    path('projects/', include('projects.urls')),
    path('portfolio/', include('portfolio.urls')),
    path('org/', include('org.urls')),
    path('api-testing/', include('apitesting.workspace_urls')),
    path('database-testing/', include('dbtesting.urls')),
    path('', RedirectView.as_view(pattern_name='dashboard', permanent=False)),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
