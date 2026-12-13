"""
URL configuration for isp_billing project.
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings

urlpatterns = [
    path('django-admin/', admin.site.urls),
    
    # API endpoints
    path('api/customers/', include('apps.customers.urls')),
    path('api/billing/', include('apps.billing.urls')),
    path('api/payments/', include('apps.payments.urls')),
    path('api/analytics/', include('apps.analytics.urls')),
    path('api/network/', include('apps.network.urls')),
    path('api/settings/', include('apps.sitesettings.urls')),
    path('api/accounting/', include('apps.accounting.urls')),
    path('api/inventory/', include('apps.inventory.urls')),
    path('api/notifications/', include('apps.notifications.urls')),
    path('api/audit/', include('apps.audit.urls')),
    path('api/backups/', include('apps.backups.urls')),
    path('api/archive/', include('apps.archive.urls')),
    path('api/loyalty/', include('apps.loyalty.urls')),
    path('api/invoicing/', include('apps.invoicing.urls')),
    path('api/tr069/', include('apps.tr069.urls')),
]

# Debug toolbar (development only)
if settings.DEBUG:
    import debug_toolbar
    urlpatterns = [
        path('__debug__/', include(debug_toolbar.urls)),
    ] + urlpatterns
