"""Loopback-only, per-user authenticated agent."""

import argparse
import fcntl
import hmac
import os
import secrets
import signal
from pathlib import Path

import zmq

from .runtime import PROTOCOL_VERSION, atomic_json
from .service import Service


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    state = args.state.expanduser().resolve()
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.umask(0o077)
    lock = (state / "agent.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    context = zmq.Context()
    socket = context.socket(zmq.REP)
    socket.setsockopt(zmq.MAXMSGSIZE, 16 * 1024 * 1024)
    socket.setsockopt(zmq.LINGER, 1000)
    port = socket.bind_to_random_port("tcp://127.0.0.1")
    token = secrets.token_hex(32)
    service = Service(state)
    endpoint = state / "endpoint.json"
    atomic_json(
        endpoint, {"port": port, "token": token, "pid": os.getpid(), "protocol": PROTOCOL_VERSION}
    )

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    try:
        while True:
            shutdown = False
            try:
                request = socket.recv_json()
                if not isinstance(request.get("token"), str) or not hmac.compare_digest(
                    request["token"], token
                ):
                    raise ValueError("Agent authentication failed")
                if request["method"] == "shutdown":
                    result = {"stopping": True}
                    shutdown = True
                else:
                    result = service.dispatch(request["method"], request.get("params", {}))
                reply = {"ok": True, "result": result}
            except Exception as error:
                reply = {"ok": False, "error": str(error)}
            socket.send_json(reply)
            if shutdown:
                break
    except KeyboardInterrupt:
        pass
    finally:
        endpoint.unlink(missing_ok=True)
        socket.close()
        context.term()
        lock.close()


if __name__ == "__main__":
    main()
