#!/usr/bin/env python3
"""
Flask + TCP server for IoT Temperature Monitoring
- Accepts JSON readings (timestamp + temperature in C/F) over HTTP POST /api/ingest
- Also accepts newline-delimited JSON over TCP (default port 9000)
- Serves a web UI showing current temp, rolling averages, and a live chart with selectable window/unit
"""

import argparse
import json
import socket
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Deque, List, Tuple

from flask import Flask, jsonify, request, render_template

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
esp32_ip = None
esp32_ip_lock = threading.Lock()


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
    print(f"[{timestamp.isoformat()}] {temp_c:.2f}°C ({c_to_f(temp_c):.2f}°F) recorded via {source}")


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

    # Extract temperature in Celsius
    temp_c = payload.get("temperature_c") or payload.get("temp_c") or payload.get("c")
    if temp_c is None and "temperature_f" in payload:
        temp_c = f_to_c(payload["temperature_f"])

    if temp_c is None:
        raise ValueError("Missing temperature_c")

    try:
        temp_c = float(temp_c)
    except Exception:
        raise ValueError("Temperature must be numeric")

    # Parse timestamp from payload, or use current time
    # Note: ESP32 sends relative time (uptime), so we use current time instead
    timestamp = now_utc()
    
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
    import socket as s
    import subprocess
    # Try to get IP from en0 interface (macOS WiFi)
    try:
        result = subprocess.run(['ifconfig', 'en0'], capture_output=True, text=True)
        for line in result.stdout.split('\n'):
            if 'inet ' in line and '127.0.0.1' not in line:
                ip_address = line.split()[1]
                break
        else:
            ip_address = "localhost"
    except:
        ip_address = "localhost"
    
    # Get ESP32 IP
    with esp32_ip_lock:
        esp_ip = esp32_ip if esp32_ip else "Not connected"
    
    return render_template("index.html", default_window=DEFAULT_WINDOW, server_ip=ip_address, esp32_ip=esp_ip)


# TCP client handler
def tcp_client_handler(client_socket: socket.socket, addr: tuple):
    global esp32_ip
    with client_socket:
        buffer = ""
        peer = f"{addr[0]}:{addr[1]}"
        print(f"[TCP] Connected: {peer}")
        # Store ESP32 IP address
        with esp32_ip_lock:
            esp32_ip = addr[0]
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
