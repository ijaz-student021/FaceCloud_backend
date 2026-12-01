from django.urls import path

from .views import AdminReviewListView, ReviewDismissView, ReviewPromptView, ReviewSubmitView

app_name = "reviews"

urlpatterns = [
    path("", ReviewSubmitView.as_view(), name="submit"),
    path("prompt/", ReviewPromptView.as_view(), name="prompt"),
    path("dismiss/", ReviewDismissView.as_view(), name="dismiss"),
    path("admin/", AdminReviewListView.as_view(), name="admin-list"),
]
