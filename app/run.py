"""Starts the web server: HTTPS on 8443 (the app) and plain HTTP on 8080 that only redirects to HTTPS.

TLS=0 serves the app over plain HTTP on 8080 instead (e.g. behind your own reverse proxy).
HTTPS_PUBLIC_PORT is the port browsers should be sent to, if you map 8443 to something else."""
import asyncio
import contextlib
import os

import uvicorn

import tls

HTTP_PORT = int(os.environ.get("HTTP_PORT", 8080))
HTTPS_PORT = int(os.environ.get("HTTPS_PORT", 8443))
PUBLIC_PORT = int(os.environ.get("HTTPS_PUBLIC_PORT", HTTPS_PORT))
LOG = os.environ.get("LOG_LEVEL", "warning")


async def redirect_app(scope, receive, send):
    if scope["type"] != "http":
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        return
    host = dict(scope["headers"]).get(b"host", b"localhost").decode("latin-1")
    host = host.rsplit(":", 1)[0] if not host.endswith("]") else host
    port = "" if PUBLIC_PORT == 443 else f":{PUBLIC_PORT}"
    qs = scope.get("query_string", b"").decode("latin-1")
    loc = f"https://{host}{port}{scope.get('path', '/')}{'?' + qs if qs else ''}"
    await send({"type": "http.response.start", "status": 308,
                "headers": [(b"location", loc.encode("latin-1")), (b"content-length", b"0")]})
    await send({"type": "http.response.body", "body": b""})


class QuietServer(uvicorn.Server):
    """Second server in the same process: leave signal handling to the main one."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


async def main():
    if os.environ.get("TLS", "1") in ("0", "false", "no", "off"):
        await uvicorn.Server(uvicorn.Config("server:app", host="0.0.0.0", port=HTTP_PORT, log_level=LOG)).serve()
        return
    tls.ensure()
    cfg = uvicorn.Config("server:app", host="0.0.0.0", port=HTTPS_PORT, log_level=LOG,
                         ssl_certfile=str(tls.CERT), ssl_keyfile=str(tls.KEY))
    cfg.load()
    tls.attach(cfg.ssl)  # lets a newly uploaded certificate take effect without a restart
    main_srv = uvicorn.Server(cfg)
    redir = QuietServer(uvicorn.Config(redirect_app, host="0.0.0.0", port=HTTP_PORT, log_level=LOG))
    side = asyncio.create_task(redir.serve())
    try:
        await main_srv.serve()
    finally:
        redir.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(side, 5)


if __name__ == "__main__":
    asyncio.run(main())
