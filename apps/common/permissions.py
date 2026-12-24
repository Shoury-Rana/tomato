"""Role-based DRF permissions."""

from rest_framework.permissions import BasePermission


def has_role(user, *roles: str) -> bool:
    return bool(user and user.is_authenticated and getattr(user, "role", None) in roles)


class IsCustomer(BasePermission):
    def has_permission(self, request, view):
        return has_role(request.user, "CUSTOMER")


class IsRestaurant(BasePermission):
    def has_permission(self, request, view):
        return has_role(request.user, "RESTAURANT")


class IsRider(BasePermission):
    def has_permission(self, request, view):
        return has_role(request.user, "RIDER")


class IsAdmin(BasePermission):
    def has_permission(self, request, view):
        return has_role(request.user, "ADMIN")


class IsCustomerOrAdmin(BasePermission):
    def has_permission(self, request, view):
        return has_role(request.user, "CUSTOMER", "ADMIN")


class IsRiderOrAdmin(BasePermission):
    def has_permission(self, request, view):
        return has_role(request.user, "RIDER", "ADMIN")
