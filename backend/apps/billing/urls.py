from django.urls import path, include
from rest_framework.routers import DefaultRouter
from apps.billing import views
from apps.billing.free_trial import FreeTrialSettingsView, FreeTrialUsesView, FreeTrialView

app_name = 'billing'

router = DefaultRouter()
router.register('plans', views.BillingPlanViewSet, basename='plans')
router.register('subscriptions', views.SubscriptionViewSet, basename='subscriptions')
router.register('transactions', views.TransactionViewSet, basename='transactions')
router.register('usage', views.UsageRecordViewSet, basename='usage')
router.register('batches', views.VoucherBatchViewSet, basename='batches')

urlpatterns = [
    path('', include(router.urls)),
    path('vouchers/generate/', views.VoucherGenerationView.as_view(), name='voucher-generate'),
    path('vouchers/redeem/', views.VoucherRedeemView.as_view(), name='voucher-redeem'),
    path('vouchers/<int:voucher_id>/send/', views.VoucherSendView.as_view(), name='voucher-send'),
    path('free-trial/', FreeTrialView.as_view(), name='free-trial'),
    path('free-trial/uses/', FreeTrialUsesView.as_view(), name='free-trial-uses'),
    path('free-trial/settings/', FreeTrialSettingsView.as_view(), name='free-trial-settings'),
    path('manual-subscribe/', views.ManualSubscriptionView.as_view(), name='manual-subscribe'),
    path('purchase-quote/', views.PurchaseQuoteView.as_view(), name='purchase-quote'),
    path('renew/session/', views.RenewPortalSessionView.as_view(), name='renew-session'),
    path('renew/summary/', views.RenewSummaryView.as_view(), name='renew-summary'),
    path('purchase-with-balance/', views.PurchaseWithBalanceView.as_view(), name='purchase-with-balance'),
    path('pppoe-import-template/', views.PPPoEImportTemplateView.as_view(), name='pppoe-import-template'),
    path('pppoe-import/', views.PPPoEBulkImportView.as_view(), name='pppoe-import'),
]
