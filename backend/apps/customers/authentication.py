from rest_framework import exceptions
from rest_framework_simplejwt.authentication import JWTAuthentication


class ScopedJWTAuthentication(JWTAuthentication):
    """
    The project's JWT authentication, plus one rule: a token with a
    `scope` claim only works where that scope allows. Today the only scope
    is the renewal pass the expired-PPPoE portal hands out (see
    apps.network.services.renew_portal) -- it may renew and pay, nothing
    else. Normal login tokens carry no scope and are unaffected.

    Refused with 403, not 401: the pass itself is valid, it just isn't a
    sign-in (and a 401 would send the app to the login page).
    """

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            return None
        user, token = result
        scope = token.get('scope')
        if scope:
            from apps.network.services.renew_portal import RENEW_SCOPE, renew_pass_allows
            if scope != RENEW_SCOPE or not renew_pass_allows(request.method, request.path_info):
                raise exceptions.PermissionDenied('Please sign in with your username and password for this.')
        return user, token
