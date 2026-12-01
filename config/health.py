"""A public "is the service up" answer for deploy smoke tests and uptime monitors.

It says only ``{"status": "ok"}`` (or 503 when the database cannot be reached): no version, host, settings or counts, so it tells an
attacker nothing. The detailed health page for administrators is ``/api/system/health/``.
"""
from django.db import connection
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import permissions, serializers
from rest_framework.response import Response
from rest_framework.views import APIView


class LiveHealthView(APIView):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = []

    @extend_schema(
        tags=["system"],
        auth=[],
        summary="Is the service up (public)",
        responses={200: inline_serializer("LiveHealth", {"status": serializers.CharField()}),
                   503: inline_serializer("LiveHealthDown", {"status": serializers.CharField()})},
    )
    def get(self, request):
        try:
            connection.ensure_connection()
        except Exception:                      # the database is down: say so, without any detail
            return Response({"status": "unavailable"}, status=503)
        return Response({"status": "ok"})
