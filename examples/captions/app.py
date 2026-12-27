"""A small local order app for the caption demo. Uses only the standard library.

Run it with `python3 app.py`, then open http://127.0.0.1:8765/.

The API has a deliberate defect: it charges the full price and ignores the
`discount` field. The second check of the demo finds it.
"""

import html
import json
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

ADDRESS = ("127.0.0.1", 8765)
PRICES = {"coffee": 4.5, "tea": 3.0}
ORDERS: dict[str, dict] = {}

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Orders</title>
<style>
body {{ font: 22px sans-serif; margin: 2em; }}
input, button {{ font: inherit; margin-right: .5em; }}
td, th {{ border: 1px solid #999; padding: .3em 1em; text-align: left; }}
table {{ border-collapse: collapse; }}
</style></head>
<body>
<h1>Order form</h1>
<form method="post" action="/orders">
<label>Item <input name="item" value="coffee"></label>
<label>Quantity <input name="quantity" value="2" size="3"></label>
<button>Place order</button>
</form>
<h2>Orders</h2>
<table><tr><th>Id</th><th>Item</th><th>Quantity</th><th>Total</th></tr>{rows}</table>
</body></html>
"""


def create_order(payload: dict) -> dict:
    """Store an order. The discount is ignored, which is the deliberate defect."""
    item, quantity = str(payload["item"]), int(payload["quantity"])
    order_id = str(len(ORDERS) + 1)
    order = {"id": order_id, "item": item, "quantity": quantity}
    order["total"] = PRICES[item] * quantity
    order["received"] = payload
    order["receivedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ORDERS[order_id] = order
    return order


def order_rows() -> str:
    cells = ("id", "item", "quantity", "total")
    return "".join(
        "<tr>" + "".join(f"<td>{html.escape(str(order[c]))}</td>" for c in cells) + "</tr>"
        for order in ORDERS.values()
    )


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            return self._send(200, "text/html", PAGE.format(rows=order_rows()))
        order = ORDERS.get(self.path.removeprefix("/orders/"))
        if order:
            return self._send_json(200, order)
        return self._send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/orders":
            return self._send_json(404, {"error": "not found"})
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        is_json = self.headers.get_content_type() == "application/json"
        try:
            payload = json.loads(body) if is_json else {k: v[0] for k, v in parse_qs(body).items()}
            order = create_order(payload)
        except (KeyError, TypeError, ValueError):
            return self._send_json(400, {"error": "invalid order"})
        if is_json:
            return self._send_json(201, order)
        return self._send(200, "text/html", PAGE.format(rows=order_rows()))

    def _send_json(self, status: int, data: dict):
        self._send(status, "application/json", json.dumps(data) + "\n")

    def _send(self, status: int, content_type: str, text: str):
        body = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Keep the recorded server terminal quiet."""


if __name__ == "__main__":
    print(f"Order app on http://{ADDRESS[0]}:{ADDRESS[1]}/", flush=True)
    ThreadingHTTPServer(ADDRESS, Handler).serve_forever()
