"""Runs the gateway: ``switchyard-gateway`` or ``python -m switchyard_gateway``.

One process per container. Scale by adding replicas, which share rate limits through
the replica heartbeat table.
"""

from __future__ import annotations

import logging
import os

import uvicorn


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("SWITCHYARD_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # httpx logs every upstream request at INFO; the ledger already records them.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(
        "switchyard_gateway.app:create_app",
        factory=True,
        host=os.environ.get("SWITCHYARD_HOST", "0.0.0.0"),  # noqa: S104 - containers listen on all interfaces
        port=int(os.environ.get("SWITCHYARD_PORT", "8080")),
        access_log=os.environ.get("SWITCHYARD_ACCESS_LOG", "0") == "1",
        # Keep idle connections open longer than clients and load balancers do, so the
        # client always closes first. If the server closes first, a client can send a
        # request on a connection that is already closing and see a disconnect error.
        timeout_keep_alive=int(os.environ.get("SWITCHYARD_KEEPALIVE_SECONDS", "75")),
        timeout_graceful_shutdown=30,
    )


if __name__ == "__main__":
    main()
