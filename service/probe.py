"""Check a running service for deployment readiness."""
import argparse
import json
import sys
from urllib.error import URLError
from urllib.request import urlopen


def check(url, timeout=3):
    with urlopen(url, timeout=timeout) as response:
        if response.status != 200:
            raise ValueError(f"Expected HTTP 200, got {response.status}")
        payload = json.loads(response.read(4096))
    if payload != {"status": "ok", "journal": "wal"}:
        raise ValueError("Service reported an unexpected health response")
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", nargs="?", default="http://127.0.0.1:8080/health")
    args = parser.parse_args()
    try:
        print(json.dumps(check(args.url), ensure_ascii=False))
    except (URLError, ValueError, TimeoutError) as exc:
        print(f"Readiness check failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
