"""Every /api/v1/* endpoint must enforce its own auth.

``hermes_cli.dashboard_auth.public_paths.allows_saas_api_passthrough`` lets a
request past the *dashboard* auth gate whenever it merely carries an
``Authorization: Bearer ...`` header::

    if path.startswith("/api/v1/biocompute/"):
        return False
    return authorization_header.strip().lower().startswith("bearer ")

The token is never validated there. That is deliberate — the SaaS endpoints do
their own JWT verification via ``Depends(get_current_user)`` /
``require_permission`` so they can accept both local HS256 and Supabase
ES256/HS256 tokens across origins. But it makes the dashboard gate a
*default-allow* policy for ``/api/v1/*``: the security of the whole prefix
rests on the assumption encoded in that docstring.

The footgun is that the assumption is invisible at the point where it breaks.
A new router added under ``/api/v1/`` without an auth dependency is instantly
reachable by anyone who sends the literal header ``Authorization: Bearer x``
— no valid token, no account — and nothing in the dashboard layer would say
so. This test makes that assumption explicit and fails the moment it stops
holding.

Endpoints that are *meant* to be reachable pre-auth (signin, signup, password
reset, the OAuth dance) are exempt via ``_SAAS_PUBLIC_PREFIXES``, which is the
same list the passthrough itself honours — so this test and the runtime policy
cannot drift apart.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

V1_DIR = (
    pathlib.Path(__file__).resolve().parent.parent
    / "tchuekam_backend"
    / "api"
    / "v1"
)

#: Dependencies that authenticate the caller. ``get_current_org`` and
#: ``require_org_role`` are transitive: both ``Depends(get_current_user)``
#: themselves (see ``tchuekam_backend/core/tenant_context.py``), and
#: ``get_current_org`` additionally enforces org membership.
AUTH_DEPENDENCIES = (
    "get_current_user",
    "get_current_active_user",
    "get_current_org",
    "require_org_role",
    "require_permission",
    "require_role",
    "require_admin",
    "require_superuser",
    "get_current_superuser",
    "get_api_key",
    "verify_api_key",
)

ROUTE_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}


def _module_prefix(tree: ast.Module) -> str:
    """The ``APIRouter(prefix=...)`` value for this module, if any."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and "APIRouter" in ast.unparse(node.func):
            for kw in node.keywords:
                if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                    return str(kw.value.value)
    return ""


def _router_level_auth(tree: ast.Module) -> bool:
    """Auth declared once on ``APIRouter(dependencies=[...])``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and "APIRouter" in ast.unparse(node.func):
            if any(d in ast.unparse(node) for d in AUTH_DEPENDENCIES):
                return True
    return False


def _route(dec: ast.expr):
    """``(method, path)`` when *dec* is an ``@router.<method>(...)`` decorator."""
    if not isinstance(dec, ast.Call):
        return None
    func = dec.func
    if not isinstance(func, ast.Attribute) or func.attr not in ROUTE_METHODS:
        return None
    path = ""
    if dec.args and isinstance(dec.args[0], ast.Constant):
        path = str(dec.args[0].value)
    return func.attr.upper(), path


def _collect_endpoints():
    """Yield ``(full_path, method, func_name, location, has_auth)`` per route."""
    assert V1_DIR.is_dir(), f"missing {V1_DIR}"
    for file in sorted(V1_DIR.glob("*.py")):
        if file.name == "__init__.py":
            continue
        tree = ast.parse(file.read_text(encoding="utf-8"))
        prefix = _module_prefix(tree)
        router_auth = _router_level_auth(tree)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            signature = ast.unparse(node.args)
            for dec in node.decorator_list:
                route = _route(dec)
                if route is None:
                    continue
                method, route_path = route
                has_auth = (
                    router_auth
                    or any(d in ast.unparse(dec) for d in AUTH_DEPENDENCIES)
                    or any(d in signature for d in AUTH_DEPENDENCIES)
                )
                full = f"/api/v1{prefix}{route_path}"
                yield (
                    full,
                    method,
                    node.name,
                    f"{file.name}:{node.lineno}",
                    has_auth,
                )


def test_endpoints_were_discovered():
    """Guard against the AST walk silently finding nothing."""
    endpoints = list(_collect_endpoints())
    assert len(endpoints) > 20, (
        f"only discovered {len(endpoints)} /api/v1 endpoints — the AST walk is "
        "probably broken, which would make this whole test vacuous"
    )


def test_every_v1_endpoint_is_authenticated_or_explicitly_public():
    """No /api/v1 endpoint may rely on the dashboard gate for its auth."""
    from hermes_cli.dashboard_auth.public_paths import (
        _SAAS_PUBLIC_PATHS,
        _SAAS_PUBLIC_PREFIXES,
        allows_saas_api_passthrough,
    )

    offenders = []
    for full, method, func, where, has_auth in _collect_endpoints():
        if has_auth:
            continue
        # Reachable pre-auth by design (signin/signup/reset, OAuth dance).
        if full in _SAAS_PUBLIC_PATHS or full.startswith(_SAAS_PUBLIC_PREFIXES):
            continue
        # Still gated on dashboard auth — the passthrough explicitly declines
        # these, so they do not need their own Bearer verification.
        if not allows_saas_api_passthrough(full, "Bearer x"):
            continue
        offenders.append(f"  {where}  {method:6s} {full}  ({func})")

    assert not offenders, (
        "These /api/v1 endpoints have no auth dependency, are not in the "
        "public-prefix allowlist, and are let through the dashboard auth gate "
        "by any request carrying a literal 'Authorization: Bearer x' header — "
        "so they are reachable with no valid token at all.\n"
        "Add Depends(get_current_user) (or require_permission / get_current_org), "
        "or add the prefix to _SAAS_PUBLIC_PREFIXES if it is genuinely public:\n"
        + "\n".join(offenders)
    )


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/biocompute/status",
        "/api/v1/biocompute/experiment/run",
    ],
)
def test_biocompute_stays_behind_the_dashboard_gate(path):
    """biocompute endpoints have no Bearer verification of their own.

    They are safe only because the passthrough declines the whole prefix. If
    that exclusion is ever dropped, they become anonymously reachable.
    """
    from hermes_cli.dashboard_auth.public_paths import allows_saas_api_passthrough

    assert allows_saas_api_passthrough(path, "Bearer x") is False
    assert allows_saas_api_passthrough(path, "") is False
