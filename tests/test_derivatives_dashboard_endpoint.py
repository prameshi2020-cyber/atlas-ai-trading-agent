import json
import threading
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from urllib.request import urlopen

from app.dashboard_server import build_handler


def test_derivatives_dashboard_endpoint_reads_snapshot_only(tmp_path):
    snapshot = tmp_path / "latest.json"
    snapshot.write_text(json.dumps({
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "provider": "test fixture",
        "mode": "read_only",
        "records": [],
        "errors": {},
    }), encoding="utf-8")
    index = tmp_path / "index.html"
    index.write_text("<html>test</html>", encoding="utf-8")
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        build_handler(
            status_path=tmp_path / "status.json",
            index_path=index,
            database_path=tmp_path / "empty.sqlite",
            derivatives_path=snapshot,
        ),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{server.server_port}/api/derivatives-intelligence") as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["status"] == "WAITING"
        assert payload["provider"] == "test fixture"
        assert payload["mode"] == "read_only"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
