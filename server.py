#!/usr/bin/env python3
"""
Flask + TCP server for IoT Temperature Monitoring
- Accepts JSON readings (timestamp + temperature in C/F) over HTTP POST /api/ingest
- Also accepts newline-delimited JSON over the legacy TCP port (default 9000)
- Serves a web UI showing current temp, rolling averages, and a live chart with selectable window/unit
"""

import argparse
import json
import socket
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Deque, List, Tuple

from flask import Flask, jsonify, request, render_template_string

DEFAULT_HTTP_HOST = "0.0.0.0"
DEFAULT_HTTP_PORT = 6942
DEFAULT_TCP_HOST = "0.0.0.0"
DEFAULT_TCP_PORT = 9000
DEFAULT_RETENTION_HOURS = 24
DEFAULT_WINDOW = "10m"

WINDOW_PRESETS = {
    "5m": 5 * 60,
    "10m": 10 * 60,
    "30m": 30 * 60,
    "1h": 60 * 60,
    "6h": 6 * 60 * 60,
    "12h": 12 * 60 * 60,
    "24h": 24 * 60 * 60,
}

app = Flask(__name__)
readings: Deque[Tuple[datetime, float]] = deque()
readings_lock = threading.Lock()
max_retention = timedelta(hours=DEFAULT_RETENTION_HOURS)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def c_to_f(celsius: float) -> float:
    return (celsius * 9.0 / 5.0) + 32.0


def f_to_c(fahrenheit: float) -> float:
    return (fahrenheit - 32.0) * 5.0 / 9.0


def parse_timestamp(value) -> datetime:
    """Accept ISO strings, epoch seconds, or return current UTC as fallback."""
    if value is None:
        return now_utc()

    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except Exception:
            return now_utc()

    if isinstance(value, str):
        try:
            cleaned = value.replace("Z", "+00:00") if value.endswith("Z") else value
            return datetime.fromisoformat(cleaned).astimezone(timezone.utc)
        except Exception:
            return now_utc()

    return now_utc()


def parse_window(param: str) -> int:
    if not param:
        param = DEFAULT_WINDOW

    normalized = param.lower()
    if normalized in WINDOW_PRESETS:
        return WINDOW_PRESETS[normalized]

    try:
        # Allow raw seconds
        seconds = int(float(normalized))
        return max(5, seconds)
    except Exception:
        return WINDOW_PRESETS[DEFAULT_WINDOW]


def add_reading(timestamp: datetime, temp_c: float, source: str) -> None:
    with readings_lock:
        readings.append((timestamp, float(temp_c)))
        cutoff = now_utc() - max_retention
        while readings and readings[0][0] < cutoff:
            readings.popleft()
    print(f"[{timestamp.isoformat()}] {temp_c:.2f}°C recorded via {source}")


def get_windowed_points(window_seconds: int) -> List[dict]:
    cutoff = now_utc() - timedelta(seconds=window_seconds)
    with readings_lock:
        windowed = [(ts, temp) for ts, temp in readings if ts >= cutoff]

    return [
        {
            "timestamp": ts.isoformat(),
            "c": temp,
            "f": c_to_f(temp),
        }
        for ts, temp in windowed
    ]


def summarize(window_seconds: int) -> dict:
    points = get_windowed_points(window_seconds)
    count = len(points)
    current = points[-1] if points else None

    if count:
        avg_c = sum(p["c"] for p in points) / count
        average = {"c": avg_c, "f": c_to_f(avg_c)}
    else:
        average = None

    return {
        "window_seconds": window_seconds,
        "count": count,
        "points": points,
        "current": current,
        "average": average,
    }


def handle_ingest_payload(payload: dict, source: str) -> None:
    if not isinstance(payload, dict):
        raise ValueError("Payload must be JSON object")

    temp_c = payload.get("temperature_c") or payload.get("temp_c") or payload.get("c")
    if temp_c is None and "temperature_f" in payload:
        temp_c = f_to_c(payload["temperature_f"])

    if temp_c is None:
        raise ValueError("Missing temperature_c or temperature_f")

    try:
        temp_c = float(temp_c)
    except Exception:
        raise ValueError("Temperature must be numeric")

    timestamp = parse_timestamp(payload.get("timestamp"))
    add_reading(timestamp, temp_c, source)


@app.post("/api/ingest")
def ingest():
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": "Expected JSON"}), 400

    try:
        handle_ingest_payload(payload, source="http")
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400

    return jsonify({"ok": True})


@app.get("/api/summary")
def summary():
    window_seconds = parse_window(request.args.get("window"))
    summary_data = summarize(window_seconds)
    return jsonify(summary_data)


@app.get("/")
def index():
    return render_template_string(
        HTML_TEMPLATE,
        default_window=DEFAULT_WINDOW,
    )

# TCP client handler
def tcp_client_handler(client_socket: socket.socket, addr: tuple):
    with client_socket:
        buffer = ""
        peer = f"{addr[0]}:{addr[1]}"
        print(f"[TCP] Connected: {peer}")
        while True:
            data = client_socket.recv(1024)
            if not data:
                print(f"[TCP] Disconnected: {peer}")
                break

            buffer += data.decode("utf-8", errors="ignore")
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.strip()
                if not line:
                    continue

                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    try:
                        # Fallback: plain number
                        payload = {"temperature_c": float(line)}
                    except Exception:
                        print(f"[TCP] Unable to parse line from {peer}: {line}")
                        continue

                try:
                    handle_ingest_payload(payload, source="tcp")
                except Exception as exc:
                    print(f"[TCP] Invalid payload from {peer}: {exc}")

# TCP listener
def tcp_listener(host: str, port: int):
    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_socket.bind((host, port))
    server_socket.listen(2)
    print(f"[TCP] Listening on {host}:{port} for newline-delimited JSON")

    while True:
        client_socket, addr = server_socket.accept()
        threading.Thread(
            target=tcp_client_handler,
            args=(client_socket, addr),
            daemon=True,
        ).start()

## --- HTML Template ---
HTML_TEMPLATE = """<!doctype html>
<html lang=\"en\">
<head>
  <meta charset=\"utf-8\" />
  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />
  <title>IoT Temperature Dashboard</title>
  <style>
    :root {
      --bg: #0f172a;
      --panel: #111827;
      --accent: #38bdf8;
      --muted: #94a3b8;
      --text: #e2e8f0;
      --danger: #f87171;
    }
    body {
      margin: 0;
      padding: 0;
      font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: radial-gradient(circle at 20% 20%, rgba(56,189,248,0.07), transparent 25%),
                  radial-gradient(circle at 80% 10%, rgba(244,114,182,0.05), transparent 25%),
                  var(--bg);
      color: var(--text);
      min-height: 100vh;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .wrap {
      width: min(1100px, 95vw);
      padding: 32px;
      border-radius: 18px;
      background: linear-gradient(135deg, rgba(255,255,255,0.03), rgba(255,255,255,0));
      box-shadow: 0 20px 60px rgba(0,0,0,0.35);
      backdrop-filter: blur(10px);
      border: 1px solid rgba(255,255,255,0.05);
    }
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      flex-wrap: wrap;
    }
    h1 {
      margin: 0;
      font-size: 26px;
      letter-spacing: 0.5px;
    }
    .controls {
      display: flex;
      gap: 12px;
      flex-wrap: wrap;
    }
    label {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 14px;
      color: var(--muted);
    }
    select {
      padding: 8px 10px;
      border-radius: 10px;
      border: 1px solid rgba(255,255,255,0.08);
      background: rgba(255,255,255,0.05);
      color: var(--text);
      min-width: 110px;
    }
    .cards {
      margin-top: 20px;
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 12px;
    }
    .card {
      padding: 16px;
      border-radius: 12px;
      background: var(--panel);
      border: 1px solid rgba(255,255,255,0.05);
    }
    .label {
      font-size: 13px;
      color: var(--muted);
      margin-bottom: 8px;
    }
    .value {
      font-size: 28px;
      font-weight: 700;
      letter-spacing: 0.3px;
    }
    .subtext {
      font-size: 13px;
      color: var(--muted);
      margin-top: 6px;
    }
    canvas {
      margin-top: 22px;
      width: 100%;
      height: 360px;
      background: var(--panel);
      border-radius: 14px;
      border: 1px solid rgba(255,255,255,0.05);
    }
    .status {
      margin-top: 10px;
      font-size: 13px;
      color: var(--muted);
    }
  </style>
</head>
<body>
  <div class=\"wrap\">
    <header>
      <div>
        <h1>IoT Temperature Dashboard</h1>
        <div class=\"subtext\">Live readings from ESP32 — select window &amp; units</div>
      </div>
      <div class=\"controls\">
        <label>
          Window
          <select id=\"window\">
            <option value=\"5m\">Last 5 minutes</option>
            <option value=\"10m\" selected>Last 10 minutes</option>
            <option value=\"30m\">Last 30 minutes</option>
            <option value=\"1h\">Last 1 hour</option>
            <option value=\"6h\">Last 6 hours</option>
            <option value=\"12h\">Last 12 hours</option>
            <option value=\"24h\">Last 24 hours</option>
          </select>
        </label>
        <label>
          Units
          <select id=\"unit\">
            <option value=\"c\">°C</option>
            <option value=\"f\">°F</option>
          </select>
        </label>
      </div>
    </header>

    <div class=\"cards\">
      <div class=\"card\">
        <div class=\"label\">Current</div>
        <div class=\"value\" id=\"currentValue\">--</div>
        <div class=\"subtext\" id=\"currentTime\">Waiting for data…</div>
      </div>
      <div class=\"card\">
        <div class=\"label\">Average (window)</div>
        <div class=\"value\" id=\"avgValue\">--</div>
        <div class=\"subtext\" id=\"avgMeta\">--</div>
      </div>
      <div class=\"card\">
        <div class=\"label\">Samples</div>
        <div class=\"value\" id=\"countValue\">0</div>
        <div class=\"subtext\" id=\"countMeta\">--</div>
      </div>
    </div>

    <canvas id=\"chart\" width=\"1000\" height=\"360\"></canvas>
    <div class=\"status\" id=\"status\">Polling /api/summary …</div>
  </div>

  <script>
    const windowSelect = document.getElementById('window');
    const unitSelect = document.getElementById('unit');
    const statusEl = document.getElementById('status');
    const currentValueEl = document.getElementById('currentValue');
    const currentTimeEl = document.getElementById('currentTime');
    const avgValueEl = document.getElementById('avgValue');
    const avgMetaEl = document.getElementById('avgMeta');
    const countValueEl = document.getElementById('countValue');
    const countMetaEl = document.getElementById('countMeta');
    const canvas = document.getElementById('chart');
    const ctx = canvas.getContext('2d');

    let pollTimer = null;

    function unitLabel(unit) {
      return unit === 'f' ? '°F' : '°C';
    }

    function formatTemp(val) {
      return Number(val).toFixed(2);
    }

    function renderChart(points, unit) {
      ctx.clearRect(0, 0, canvas.width, canvas.height);

      if (!points || !points.length) {
        ctx.fillStyle = '#94a3b8';
        ctx.font = '14px Inter, sans-serif';
        ctx.fillText('Waiting for data…', 16, 24);
        return;
      }

      const times = points.map(p => new Date(p.timestamp).getTime());
      const values = points.map(p => unit === 'f' ? p.f : p.c);

      const minTime = Math.min(...times);
      const maxTime = Math.max(...times);
      const minVal = Math.min(...values);
      const maxVal = Math.max(...values);

      const padding = 50;
      const width = canvas.width - padding * 2;
      const height = canvas.height - padding * 2;

      const timeRange = Math.max(1, maxTime - minTime);
      const valRange = Math.max(0.5, maxVal - minVal);

      function xFor(t) {
        return padding + ((t - minTime) / timeRange) * width;
      }
      function yFor(v) {
        return padding + height - ((v - minVal) / valRange) * height;
      }

      // Axes
      ctx.strokeStyle = 'rgba(255,255,255,0.08)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padding, padding);
      ctx.lineTo(padding, padding + height);
      ctx.lineTo(padding + width, padding + height);
      ctx.stroke();

      // Line
      ctx.strokeStyle = '#38bdf8';
      ctx.lineWidth = 2;
      ctx.beginPath();
      points.forEach((p, i) => {
        const x = xFor(times[i]);
        const y = yFor(values[i]);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();

      // Points
      ctx.fillStyle = '#38bdf8';
      points.forEach((p, i) => {
        const x = xFor(times[i]);
        const y = yFor(values[i]);
        ctx.beginPath();
        ctx.arc(x, y, 3, 0, Math.PI * 2);
        ctx.fill();
      });

      // Labels
      ctx.fillStyle = '#94a3b8';
      ctx.font = '12px Inter, sans-serif';
      ctx.fillText(`${formatTemp(minVal)}${unitLabel(unit)}`, 8, padding + height);
      ctx.fillText(`${formatTemp(maxVal)}${unitLabel(unit)}`, 8, padding + 12);
    }

    async function fetchData() {
      const windowValue = windowSelect.value;
      try {
        const resp = await fetch(`/api/summary?window=${windowValue}`);
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const data = await resp.json();
        updateUI(data);
        statusEl.textContent = `Updated ${(new Date()).toLocaleTimeString()} — window ${windowValue}`;
      } catch (err) {
        statusEl.textContent = `Error fetching data: ${err.message}`;
      }
    }

    function updateUI(data) {
      const unit = unitSelect.value;
      const points = data.points || [];
      const current = data.current;
      const average = data.average;

      if (current) {
        const value = unit === 'f' ? current.f : current.c;
        currentValueEl.textContent = `${formatTemp(value)}${unitLabel(unit)}`;
        currentTimeEl.textContent = new Date(current.timestamp).toLocaleString();
      } else {
        currentValueEl.textContent = '--';
        currentTimeEl.textContent = 'Waiting for data…';
      }

      if (average) {
        const value = unit === 'f' ? average.f : average.c;
        avgValueEl.textContent = `${formatTemp(value)}${unitLabel(unit)}`;
        avgMetaEl.textContent = `Across ${points.length} sample(s)`;
      } else {
        avgValueEl.textContent = '--';
        avgMetaEl.textContent = 'No data yet';
      }

      countValueEl.textContent = points.length;
      if (points.length) {
        const first = new Date(points[0].timestamp);
        const last = new Date(points[points.length - 1].timestamp);
        countMetaEl.textContent = `${first.toLocaleTimeString()} – ${last.toLocaleTimeString()}`;
      } else {
        countMetaEl.textContent = '--';
      }

      renderChart(points, unit);
    }

    function startPolling() {
      if (pollTimer) clearInterval(pollTimer);
      fetchData();
      pollTimer = setInterval(fetchData, 2000);
    }

    windowSelect.addEventListener('change', startPolling);
    unitSelect.addEventListener('change', () => fetchData());

    startPolling();
  </script>
</body>
</html>
"""

def main():
    parser = argparse.ArgumentParser(description="Flask dashboard + TCP ingest for ESP32 temps")
    parser.add_argument("--http-host", default=DEFAULT_HTTP_HOST, help="Host for Flask app")
    parser.add_argument("--http-port", type=int, default=DEFAULT_HTTP_PORT, help="Port for Flask app")
    parser.add_argument("--tcp-host", default=DEFAULT_TCP_HOST, help="Host for TCP ingest")
    parser.add_argument("--tcp-port", type=int, default=DEFAULT_TCP_PORT, help="Port for TCP ingest")
    parser.add_argument("--retention-hours", type=int, default=DEFAULT_RETENTION_HOURS, help="How long to keep readings in memory")
    parser.add_argument("--disable-tcp", action="store_true", help="Disable TCP listener (use HTTP /api/ingest only)")

    args = parser.parse_args()

    global max_retention
    max_retention = timedelta(hours=args.retention_hours)

    if not args.disable_tcp:
        threading.Thread(
            target=tcp_listener,
            args=(args.tcp_host, args.tcp_port),
            daemon=True,
        ).start()
        print(f"TCP ingest: {args.tcp_host}:{args.tcp_port}")
    else:
        print("TCP ingest disabled; expecting HTTP POST to /api/ingest")

    print(f"Flask UI: http://{args.http_host}:{args.http_port}/")
    app.run(host=args.http_host, port=args.http_port, debug=False)


if __name__ == "__main__":
    main()
