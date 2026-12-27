"""External verifier for the caption demo. Uses only the standard library.

Usage: python3 verify.py create-order | order-discount

It reads the order from the running app, compares what it observes and writes
`<id>.json` into DEMOREC_RESULTS_DIR.
"""

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

ORDER_URL = "http://127.0.0.1:8765/orders/1"


def create_order(order: dict) -> tuple[bool, str]:
    observed = f"{order['quantity']} x {order['item']}"
    return observed == "2 x coffee", f"Order {order['id']} holds {observed}, sent 2 x coffee"


def order_discount(order: dict) -> tuple[bool, str]:
    full = 4.5 * order["quantity"]
    expected = round(full * (1 - order["received"]["discount"]), 2)
    message = f"Total is {order['total']:.2f}, expected {expected:.2f} after the discount"
    return abs(order["total"] - expected) < 0.005, message


CHECKS = {"create-order": create_order, "order-discount": order_discount}


def observe(check_id: str) -> tuple[str, str]:
    """Return the status and message of one check."""
    try:
        with urlopen(ORDER_URL, timeout=5) as response:
            passed, message = CHECKS[check_id](json.load(response))
    except (URLError, KeyError, ValueError) as error:
        return "BLOCKED", f"Could not read the order: {error}"
    return ("PASS" if passed else "FAIL"), message


def main(check_id: str):
    started = time.monotonic()
    status, message = observe(check_id)
    result = {
        "id": check_id,
        "status": status,
        "message": message,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "durationMs": round((time.monotonic() - started) * 1000, 1),
    }
    target = Path(os.environ["DEMOREC_RESULTS_DIR"]) / f"{check_id}.json"
    staged = target.with_suffix(".tmp")
    staged.write_text(json.dumps(result), encoding="utf-8")
    os.replace(staged, target)  # the recorder never reads a half-written file
    print(f"{status} {check_id}: {message}")


if __name__ == "__main__":
    main(sys.argv[1])
