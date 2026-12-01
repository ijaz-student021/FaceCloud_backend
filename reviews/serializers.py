from rest_framework import serializers

from .models import COMMENT_MAX_LENGTH, ServiceReview


class StrictRatingField(serializers.IntegerField):
    """A whole number of stars: refuses ``true``, ``4.5`` and ``"4.5"`` instead of rounding them."""

    def to_internal_value(self, data):
        if isinstance(data, bool) or (isinstance(data, float) and not data.is_integer()) or (isinstance(data, str) and not data.strip().isdigit()):
            self.fail("invalid")
        return super().to_internal_value(data)


class ReviewPromptSerializer(serializers.Serializer):
    should_ask = serializers.BooleanField(help_text="True only for a user-portal person who has neither reviewed nor dismissed the question.")
    eligible = serializers.BooleanField(help_text="Whether this account is ever asked (user-portal people only; never moderators or administrators).")
    status = serializers.ChoiceField(choices=["not_asked", *ServiceReview.Status.values], help_text="What the person has done with the question so far.")


class ReviewSubmitSerializer(serializers.Serializer):
    rating = StrictRatingField(min_value=1, max_value=5)
    comment = serializers.CharField(max_length=COMMENT_MAX_LENGTH, required=False, allow_blank=True, default="", trim_whitespace=True)


class OwnReviewSerializer(serializers.ModelSerializer):
    source = serializers.CharField(read_only=True, help_text="Where the card was shown; `download` for now.")      # a plain string: a choice list here collides with the other "source" enums in the schema
    status = serializers.CharField(read_only=True, help_text="`submitted` or `dismissed`.")

    class Meta:
        model = ServiceReview
        fields = ("id", "status", "rating", "comment", "source", "created_at")
        read_only_fields = fields


class AdminReviewSerializer(serializers.ModelSerializer):
    """One review as an administrator sees it: the stars, the comment and who wrote it."""

    user_id = serializers.IntegerField(read_only=True)
    username = serializers.CharField(source="user.username", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)
    source = serializers.CharField(read_only=True)
    full_name = serializers.CharField(source="user.full_name", read_only=True, help_text="First and last name, or the username when there is none.")

    class Meta:
        model = ServiceReview
        fields = ("id", "rating", "comment", "source", "created_at", "user_id", "username", "email", "full_name")
        read_only_fields = fields


class ReviewSummarySerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="Submitted reviews.")
    average = serializers.FloatField(allow_null=True, help_text="Average stars of the submitted reviews, rounded to 2 places; null when there are none.")
    distribution = serializers.DictField(child=serializers.IntegerField(), help_text='Submitted reviews per star, keys "1" to "5".')
    dismissed = serializers.IntegerField(help_text="People who closed the question without reviewing.")


class AdminReviewListSerializer(serializers.Serializer):
    count = serializers.IntegerField(help_text="Reviews matching the filter.")
    results = AdminReviewSerializer(many=True)
    summary = ReviewSummarySerializer()
