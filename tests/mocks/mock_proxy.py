#!/usr/bin/env python3
"""A plain HTTP CONNECT proxy for lab tests (not shipped). Usage: mock_proxy.py <port> [user:password]"""
import base64
import socket
import sys
import threading


def pump(source, target):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            target.sendall(data)
    except OSError:
        pass
    finally:
        for item in (source, target):
            try:
                item.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def handle(client, credentials):
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = client.recv(4096)
        if not chunk:
            client.close()
            return
        head += chunk
    lines = head.decode(errors="replace").split("\r\n")
    method, target = lines[0].split(" ")[:2]
    if credentials:
        expected = "Basic " + base64.b64encode(credentials.encode()).decode()
        given = next((line.split(":", 1)[1].strip() for line in lines if line.lower().startswith("proxy-authorization:")), "")
        if given != expected:
            client.sendall(b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="lab"\r\nContent-Length: 0\r\n\r\n')
            client.close()
            return
    if method != "CONNECT":
        client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
        client.close()
        return
    host, port = target.rsplit(":", 1)
    try:
        upstream = socket.create_connection((host, int(port)), timeout=10)
    except OSError:
        client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
        client.close()
        return
    client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
    threading.Thread(target=pump, args=(client, upstream), daemon=True).start()
    pump(upstream, client)


def main():
    credentials = sys.argv[2] if len(sys.argv) > 2 else ""
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", int(sys.argv[1])))
    server.listen(50)
    while True:
        client, _ = server.accept()
        threading.Thread(target=handle, args=(client, credentials), daemon=True).start()


main()
