"""Check that a request comes from this repository's report workflow on GitHub Actions.

The workflow asks GitHub for an OpenID Connect token (a JWT signed by GitHub) and sends it as
"Authorization: Bearer <token>". The token names the repository, workflow and branch it was issued to,
so no shared secret is needed: we check GitHub's signature and those claims.
"""
from __future__ import annotations

import jwt

ISSUER = "https://token.actions.githubusercontent.com"
AUDIENCE = "uwba-reports"
_jwks = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks", cache_keys=True, lifespan=3600)


def verify_worker(auth_header: str | None, repo: str, workflow_file: str = "city-reports.yml") -> dict:
    """Claims of a valid token from <repo>'s workflow on main; raises ValueError otherwise."""
    if not repo or not auth_header or not auth_header.startswith("Bearer "):
        raise ValueError("missing token")
    token = auth_header[len("Bearer "):]
    try:
        key = _jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], audience=AUDIENCE, issuer=ISSUER)
    except jwt.PyJWTError as e:
        raise ValueError(f"invalid token: {e}") from e
    if claims.get("repository", "").lower() != repo.lower():
        raise ValueError("token is for another repository")
    if claims.get("ref") != "refs/heads/main":
        raise ValueError("token is not for main")
    if not claims.get("workflow_ref", "").lower().startswith(f"{repo}/.github/workflows/{workflow_file}@".lower()):
        raise ValueError("token is for another workflow")
    return claims
