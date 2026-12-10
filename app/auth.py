"""Bearer-only access on the numeric loopback origin."""

import hmac

from fastapi import HTTPException, Request


async def require_api_key(request: Request) -> None:
    if request.client is None or request.client.host != "127.0.0.1":
        raise HTTPException(403, detail="Loopback is required.")
    expected_host = f"127.0.0.1:{request.scope['server'][1]}"
    if request.headers.getlist("host") != [expected_host]:
        raise HTTPException(403, detail="Invalid loopback host.")
    values = request.headers.getlist("authorization")
    scheme, _, supplied = values[0].partition(" ") if len(values) == 1 else ("", "", "")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        supplied.encode("utf-8"), request.app.state.token.encode("ascii")
    ):
        raise HTTPException(
            401, detail="A valid local Bearer token is required.", headers={"WWW-Authenticate": "Bearer"},
        )
