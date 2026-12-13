from django.urls import path, include
from rest_framework.routers import DefaultRouter
from apps.network import views
from apps.network.api.views import HotspotStatusView
from apps.network.locations import AccessPointViewSet, HotspotLocationViewSet
from apps.network.loadtest_views import LoadTestViewSet

router = DefaultRouter()
router.register(r'routers', views.RouterViewSet, basename='routers')
router.register(r'hotspot-locations', HotspotLocationViewSet, basename='hotspot-locations')
router.register(r'access-points', AccessPointViewSet, basename='access-points')
router.register(r'load-tests', LoadTestViewSet, basename='load-tests')

urlpatterns = [
    path('', include(router.urls)),
    path('hotspot/status/', HotspotStatusView.as_view(), name='hotspot-status'),
    path('online-users/', views.OnlineUsersView.as_view(), name='online-users'),
    path('online-users/<int:pk>/disconnect/', views.DisconnectSessionView.as_view(), name='online-user-disconnect'),
    path('my-session/', views.MySessionView.as_view(), name='my-session'),
]
