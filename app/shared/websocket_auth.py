from starlette.websockets import WebSocket

PROTOCOL = "teampling.v1"
BEARER_PREFIX = "bearer."


async def accept_authenticated_protocol(websocket: WebSocket, legacy_token: str | None) -> str:
    offered = websocket.scope.get("subprotocols", [])
    if PROTOCOL in offered:
        token = next((value[len(BEARER_PREFIX):] for value in offered if value.startswith(BEARER_PREFIX)), "")
        await websocket.accept(subprotocol=PROTOCOL)
        return token
    await websocket.accept()
    return legacy_token or ""
