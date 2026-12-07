from http.server import BaseHTTPRequestHandler
import json
import urllib.request
import urllib.error
from datetime import datetime, timezone

class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            url = "https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=5m&limit=50"
            with urllib.request.urlopen(url, timeout=8) as response:
                candles = json.load(response)
            prices = [float(c[4]) for c in candles]
            closed = prices[:-1]
            if len(closed) < 25:
                raise ValueError("Insufficient data")
            result = {"ok": True, "mode": "educational_read_only", "symbol": "BTCUSDT", "price": prices[-1], "ma7": sum(closed[-7:])/7, "ma25": sum(closed[-25:])/25, "timestamp": datetime.now(timezone.utc).isoformat()}
            status = 200
        except urllib.error.HTTPError as exc:
            print(f"Market data upstream HTTP {exc.code}", flush=True)
            error_body = exc.read(4096).decode("utf-8", errors="replace")
            print(f"Binance response: {error_body!r}", flush=True)
            result = {"ok": False, "error": "Upstream HTTP error", "upstream_status": exc.code}
            status = 502
        except Exception as exc:
            print(f"Market data error: {type(exc).__name__}", flush=True)
            result = {"ok": False, "error": "Market data unavailable", "error_type": type(exc).__name__}
            status = 502
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())
