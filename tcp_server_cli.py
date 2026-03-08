#!/usr/bin/env python3
"""
TCP Server for IoT Temperature Monitoring - CLI Version
TELE 6550 Project - Desktop Application

This server receives temperature data from an ESP32 device
and displays it on the console in real-time.

Accepts both plain text and JSON formats:
- Plain: "Temperature: XX.XX°F (XX.XX°C)"
- JSON: {"temperature_c": XX.XX, "temperature_f": XX.XX}
"""

import socket
import sys
import json
from datetime import datetime

# Server configuration
HOST = '0.0.0.0'  # Listen on all available interfaces
PORT = 9000       # Port to listen on (must match ESP32 configuration)

def parse_temperature_line(line):
    """Parse temperature from JSON format with timestamp"""
    line = line.strip()
    if not line:
        return None
    
    # Try JSON format: {"timestamp": "...", "temperature_c": XX.XX}
    try:
        data = json.loads(line)
        temp_c = data.get('temperature_c') or data.get('temp_c') or data.get('c')
        timestamp = data.get('timestamp')
        
        if temp_c is not None:
            temp_c = float(temp_c)
            temp_f = (temp_c * 9.0 / 5.0) + 32.0
            return (temp_c, temp_f, timestamp)
    except (json.JSONDecodeError, ValueError, KeyError):
        pass
    
    return None

def main():
    """Main server function to receive and display temperature data"""
    
    # Create a TCP/IP socket
    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    
    try:
        # Bind the socket to the address and port
        server_socket.bind((HOST, PORT))
        server_socket.listen(1)
        
        print("=" * 60)
        print("IoT Temperature Monitoring Server - CLI Mode")
        print("=" * 60)
        print(f"Server listening on {HOST}:{PORT}")
        print("Waiting for ESP32 connection...\n")
        
        # Wait for a connection
        client_socket, client_address = server_socket.accept()
        print(f"✓ Connected to ESP32 at {client_address[0]}:{client_address[1]}")
        print("=" * 60)
        print("Receiving temperature data:\n")
        
        # Receive data from the client
        buffer = ""
        while True:
            data = client_socket.recv(1024)
            
            if not data:
                print("\n✗ Connection closed by ESP32")
                break
            
            # Decode received data and add to buffer
            buffer += data.decode('utf-8', errors='ignore')
            
            # Process complete lines
            while '\n' in buffer:
                line, buffer = buffer.split('\n', 1)
                
                # Try to parse temperature
                result = parse_temperature_line(line)
                if result:
                    temp_c, temp_f, esp_timestamp = result
                    # Use ESP32 timestamp if provided, otherwise use current time
                    if esp_timestamp:
                        timestamp_display = esp_timestamp
                    else:
                        timestamp_display = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                    print(f"[{timestamp_display}] Temperature: {temp_c:.2f}°C ({temp_f:.2f}°F)")
                    sys.stdout.flush()  # Ensure immediate output
                elif line.strip():
                    # Print raw line if we can't parse it
                    timestamp_display = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                    print(f"[{timestamp_display}] Raw: {line.strip()}")
                    sys.stdout.flush()
    
    except KeyboardInterrupt:
        print("\n\n✓ Server stopped by user")
    
    except Exception as e:
        print(f"\n✗ Error: {e}")
    
    finally:
        # Clean up connections
        try:
            client_socket.close()
        except:
            pass
        server_socket.close()
        print("Server socket closed")

if __name__ == "__main__":
    main()
