"""Exercise a Mihomo binary against local TLS servers with fixed HTTP versions."""

import argparse
import contextlib
import json
import secrets
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


@contextlib.contextmanager
def process(command, **kwargs):
    with subprocess.Popen(command, **kwargs) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def check(binary, fixtures, *, trust):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    controller = f"127.0.0.1:{port}"
    secret = secrets.token_hex(16)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(path):
        req = urllib.request.Request(
            f"http://{controller}{path}", headers={"Authorization": f"Bearer {secret}"}
        )
        with opener.open(req, timeout=5) as response:
            return json.load(response)

    with tempfile.TemporaryDirectory(prefix="mihomo-urltest-") as temporary:
        config = {
            "allow-lan": False,
            "mode": "rule",
            "external-controller": controller,
            "secret": secret,
            "log-level": "silent",
            "tun": {"enable": False},
            "dns": {"enable": False},
            "geo-auto-update": False,
            "rules": ["MATCH,REJECT"],
        }
        if trust:
            config["tls"] = {
                "custom-certifactes": list(dict.fromkeys(
                    fixture["Certificate"] for fixture in fixtures.values()
                )),
            }
        path = Path(temporary) / "config.yaml"
        path.write_text(json.dumps(config), encoding="utf-8")
        with process([binary, "-d", temporary, "-f", path], stdout=subprocess.DEVNULL):
            for _ in range(60):
                try:
                    request("/version")
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("isolated Mihomo controller did not start")

            result = {}
            for protocol, fixture in fixtures.items():
                url = fixture["URL"]
                query = urllib.parse.urlencode({"url": url, "expected": "200", "timeout": "3000"})
                try:
                    request(f"/proxies/DIRECT/delay?{query}")
                except urllib.error.HTTPError as exc:
                    if exc.code != 503:
                        raise
                sample = request("/proxies/DIRECT")["extra"][url]
                result[protocol] = sample["alive"] and sample["history"][-1]["delay"] > 0
            return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--stock", type=Path)
    args = parser.parse_args()

    with process([args.fixture.resolve()], stdout=subprocess.PIPE, text=True) as fixture:
        endpoints = json.loads(fixture.stdout.readline())
        scenarios = [
            ("Patched core with trusted certificate", args.candidate, True, {"http1": True, "http2": True}),
            ("Patched core without trusted certificate", args.candidate, False, {"http1": False, "http2": False}),
        ]
        if args.stock:
            scenarios.insert(0, ("Stock core with trusted certificate", args.stock, True, {"http1": True, "http2": False}))
        for label, binary, trust, expected in scenarios:
            actual = check(binary.resolve(), endpoints, trust=trust)
            print(f"{label}: {actual}", flush=True)
            if actual != expected:
                raise SystemExit(f"expected {expected}, got {actual}")


if __name__ == "__main__":
    main()
