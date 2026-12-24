from django.urls import include, path

from desk.views.account import SignIn, code

urlpatterns = [
    path("login/", SignIn.as_view(), name="login"),
    path("login/code/", code, name="code"),
    path("", include("django.contrib.auth.urls")),
    path("", include("desk.urls")),
]
