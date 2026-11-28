"""Apply the receiving service's identity and node grant to observation routes."""

from dataclasses import dataclass

from flask import g, request

from web.api_responses import error_response


@dataclass(frozen=True)
class ObservationAccess:
    actor_ref: str | None
    allowed: bool = False


def protect_observations(app, node_id, write_operations, authorize, *, read_operations=None):
    """Use a server-side authorizer on every request to a dedicated API app.

    The caller resolves identity, expiry, resource scope and write-origin policy
    through its existing authority. A missing or invalid decision fails closed.
    """
    if not callable(authorize):
        raise TypeError("Observation access requires a server-side authorizer")
    read_operations = read_operations or {}

    @app.before_request
    def check_access():
        operation = "read"
        if request.method == "POST":
            operation = write_operations.get(request.path, operation)
        elif request.method in ("GET", "HEAD"):
            operation = read_operations.get(request.path, operation)
        try:
            decision = authorize(request, node_id, operation)
        except Exception:
            decision = None
        if (
            not isinstance(decision, ObservationAccess)
            or type(decision.allowed) is not bool
            or (decision.actor_ref is not None and (not isinstance(decision.actor_ref, str) or not decision.actor_ref))
            or (decision.allowed and decision.actor_ref is None)
        ):
            return error_response(code="OBSERVATION_AUTH_UNAVAILABLE", message="Observation access unavailable", http_status=503)
        if decision.actor_ref is None:
            return error_response(code="OBSERVATION_SIGN_IN_REQUIRED", message="Sign in to view this observation", http_status=401)
        if not decision.allowed:
            return error_response(code="OBSERVATION_FORBIDDEN", message="This operation is outside your observation access", http_status=403)
        g.observation_actor = decision.actor_ref

    @app.after_request
    def disable_shared_caching(response):
        response.headers["Cache-Control"] = "private, no-store"
        return response
