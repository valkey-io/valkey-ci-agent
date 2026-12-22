"""Check whether cluster creation and replica addition recover after a handshake expires.

Exit 0 when both callers recover, 1 for a behavior failure, or 2 when setup or fault injection is inconclusive.
"""

import argparse
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory


class JoinFailed(Exception):
    """The CLI returned an error, hung after connectivity returned, or left the cluster incomplete."""


def wait_for(condition: Callable[[], bool], message: str) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        if time.monotonic() >= deadline:
            raise TimeoutError(message)
        time.sleep(0.05)


@contextmanager
def running(args: list[str], output: Path) -> Iterator[subprocess.Popen]:
    with output.open("w") as log, subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()


@dataclass
class Node:
    cli: str
    port: int
    log: Path

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def command(self, *args: str) -> str:
        return subprocess.check_output(
            [self.cli, "-h", "127.0.0.1", "-p", str(self.port), "--raw", *args], text=True, timeout=5,
        ).strip()

    def joined(self, size: int) -> bool:
        fields = dict(line.split(":", 1) for line in self.command("CLUSTER", "INFO").splitlines() if ":" in line)
        return fields.get("cluster_state") == "ok" and fields.get("cluster_known_nodes") == str(size)


def start_node(stack: ExitStack, root: Path, checkout: Path) -> Node:
    root.mkdir()
    with socket.socket() as client, socket.socket() as bus:
        client.bind(("127.0.0.1", 0))
        bus.bind(("127.0.0.1", 0))
        port, bus_port = client.getsockname()[1], bus.getsockname()[1]
    server_log = root / "server.log"
    process = stack.enter_context(running([
        str(checkout / "src/valkey-server"), "--dir", str(root), "--bind", "127.0.0.1", "--port", str(port),
        "--cluster-port", str(bus_port), "--cluster-enabled", "yes", "--cluster-node-timeout", "1000",
        "--enable-debug-command", "local", "--save", "",
    ], server_log))
    node = Node(str(checkout / "src/valkey-cli"), port, server_log)

    def ready() -> bool:
        if process.poll() is not None:
            raise RuntimeError(f"server exited during startup: {node.log.read_text()[-1500:]}")
        return "Ready to accept connections" in node.log.read_text()

    wait_for(ready, "local server did not become ready")
    if f"process_id:{process.pid}" not in node.command("INFO", "SERVER").splitlines():
        raise RuntimeError("unexpected server on loopback port")
    return node


def join(nodes: list[Node], command: list[str], output: Path, *, drop_at: list[Node], senders: list[Node]) -> None:
    # Drop only incoming MEET packets. Existing cluster links remain healthy during add-node.
    for node in drop_at:
        if node.command("DEBUG", "DROP-CLUSTER-PACKET-FILTER", "2") != "OK":
            raise RuntimeError("could not enable the cluster MEET packet filter")
    with running([nodes[0].cli, "--cluster-yes", "--cluster", *command], output) as process:
        if drop_at:
            def expired() -> bool:
                if process.poll() is not None:
                    raise JoinFailed(f"command finished before handshakes expired: {output.read_text()[-1000:]}")
                return all("Clusterbus handshake timeout" in node.log.read_text() for node in senders)

            wait_for(expired, "could not establish an expired handshake on each joining node")
            for node in drop_at:
                if node.command("DEBUG", "DROP-CLUSTER-PACKET-FILTER", "-1") != "OK":
                    raise RuntimeError("could not restore cluster connectivity")
        try:
            status = process.wait(timeout=20)
        except subprocess.TimeoutExpired as exc:
            raise JoinFailed(f"{command[0]} did not finish within 20s: {output.read_text()[-1000:]}") from exc
        if status != 0:
            raise JoinFailed(f"{command[0]} exited {status}: {output.read_text()[-1000:]}")
    try:
        wait_for(lambda: all(node.joined(len(nodes)) for node in nodes), "nodes did not agree on membership and state")
    except TimeoutError as exc:
        raise JoinFailed(str(exc)) from exc


def check(checkout: Path, caller: str) -> None:
    with TemporaryDirectory() as directory, ExitStack() as stack:
        root = Path(directory)
        nodes = [start_node(stack, root / str(i), checkout) for i in range(3)]
        fault = caller == "create"
        join(nodes, ["create", *(node.address for node in nodes)], root / "create.log",
             drop_at=nodes[:1] if fault else [], senders=nodes[1:] if fault else [])
        if not fault:
            print("PASS healthy create: three primaries joined", flush=True)
            replica = start_node(stack, root / "replica", checkout)
            join([*nodes, replica], ["add-node", replica.address, nodes[0].address, "--cluster-replica"],
                 root / "add.log", drop_at=nodes, senders=[replica])
            if replica.command("ROLE").splitlines()[0] not in {"slave", "replica"}:
                raise JoinFailed("add-node finished without configuring a replica")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="checkout containing built src/valkey-server and src/valkey-cli")
    checkout = parser.parse_args().checkout.resolve()
    result = 0
    for caller in ("create", "add-node"):
        try:
            check(checkout, caller)
        except JoinFailed as exc:
            print(f"FAIL {caller}: {exc}", flush=True)
            result = 1
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"INCONCLUSIVE {caller}: {exc}", flush=True)
            return 2
        else:
            print(f"PASS {caller}: cluster joined after observed handshake expiry", flush=True)
    return result


if __name__ == "__main__":
    sys.exit(main())
