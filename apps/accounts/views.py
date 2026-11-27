from django.contrib.auth import get_user_model
from django.db import DatabaseError, transaction
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenRefreshView

from apps.accounts.services import authenticate_central_tenant_user
from apps.audit.services import record_audit
from apps.core.exceptions import (
    CentralMasterUnavailable,
    CentralUpdateRejected,
    TixeliseAPIException,
)
from apps.core.permissions import IsTenantAdmin

from .serializers import (
    ChangePasswordSerializer,
    LoginSerializer,
    MeSerializer,
    build_tokens,
)

User = get_user_model()


class LoginView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user"]
        tenant = serializer.validated_data["tenant"]
        role = serializer.validated_data["role"]

        refresh, access = build_tokens(user, tenant, role)

        record_audit(
            actor=user,
            tenant=tenant,
            action="auth.login",
            target_type="user",
            target_id=user.id,
            metadata={
                "role": role,
                "central_user_provisioned": serializer.validated_data.get(
                    "central_user_provisioned", False
                ),
            },
        )

        return Response(
            {
                "refresh": refresh,
                "access": access,
                "role": role,
                "tenant": (
                    {
                        "id": tenant.id,
                        "code": tenant.code,
                        "name": tenant.name,
                        "timezone": tenant.timezone,
                        "currency": tenant.currency,
                    }
                    if tenant
                    else None
                ),
            },
            status=status.HTTP_200_OK,
        )


class MeView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(MeSerializer(request.user).data)


class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated, IsTenantAdmin]

    def post(self, request):
        serializer = ChangePasswordSerializer(
            data=request.data, context={"user": request.user}
        )
        serializer.is_valid(raise_exception=True)
        current_password = serializer.validated_data["current_password"]
        new_password = serializer.validated_data["new_password"]
        membership = request.membership
        tenant = request.tenant_obj

        if not membership.central_user_id:
            raise CentralUpdateRejected(
                "No central account is linked to this user, so the password was not changed."
            )

        if not authenticate_central_tenant_user(
            tenant.code, request.user.username, current_password
        ):
            raise serializers.ValidationError(
                {"current_password": "Current password doesn't match."}
            )

        from apps.platform_admin.views import update_central_user_password

        update_central_user_password(
            tenant.code, membership.central_user_id, new_password
        )

        try:
            with transaction.atomic():
                request.user.set_password(new_password)
                request.user.save(update_fields=["password"])
        except DatabaseError as local_error:
            try:
                update_central_user_password(
                    tenant.code, membership.central_user_id, current_password
                )
            except (CentralMasterUnavailable, CentralUpdateRejected) as rollback_error:
                raise TixeliseAPIException(
                    detail=(
                        "The central password was updated, but the local update failed "
                        "and the central password could not be restored. Contact support."
                    ),
                    code="PASSWORD_CHANGE_PARTIAL_FAILURE",
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                ) from rollback_error
            raise TixeliseAPIException(
                detail=(
                    "The local password update failed. The central password was "
                    "restored; please try again."
                ),
                code="PASSWORD_CHANGE_FAILED",
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from local_error

        record_audit(
            actor=request.user,
            tenant=tenant,
            action="auth.password_changed",
            target_type="user",
            target_id=request.user.id,
        )
        return Response({"detail": "Password updated."}, status=status.HTTP_200_OK)


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        # Stateless Phase 1: client discards tokens. Refresh-token
        # blacklisting can be added later with the token_blacklist app.
        return Response({"detail": "Signed out."}, status=status.HTTP_200_OK)


class LoginRefreshView(TokenRefreshView):
    """POST {refresh} -> rotated refresh + new access (claims preserved)."""
