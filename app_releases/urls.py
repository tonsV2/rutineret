from django.urls import path

from . import views

app_name = "app_releases"

urlpatterns = [
    path(
        "android/latest/",
        views.LatestAndroidReleaseView.as_view(),
        name="android_latest",
    ),
    path(
        "android/latest/apk/",
        views.LatestAndroidApkView.as_view(),
        name="android_latest_apk",
    ),
    path(
        "android/releases/",
        views.PublishAndroidReleaseView.as_view(),
        name="android_release_publish",
    ),
    path(
        "android/releases/<int:version_code>/apk/",
        views.AndroidApkDownloadView.as_view(),
        name="android_release_apk",
    ),
]
