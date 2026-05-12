import socket
import ssl
import sys
import urllib.request


def is_listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def cert_service_scheme(port: int) -> str:
    urls = (
        f"https://127.0.0.1:{port}/api/me",
        f"http://127.0.0.1:{port}/api/me",
    )
    context = ssl._create_unverified_context()
    for url in urls:
        try:
            kwargs = {"timeout": 2}
            if url.startswith("https://"):
                kwargs["context"] = context
            with urllib.request.urlopen(url, **kwargs) as response:
                body = response.read(4096)
            if response.status == 200 and b"authenticated" in body:
                return "https" if url.startswith("https://") else "http"
        except Exception:
            continue
    return ""


def main() -> int:
    start_port = int(sys.argv[1]) if len(sys.argv) > 1 else 58000
    end_port = int(sys.argv[2]) if len(sys.argv) > 2 else start_port

    for port in range(start_port, end_port + 1):
        if is_listening(port):
            scheme = cert_service_scheme(port)
            if scheme:
                print(f"{port}|running|{scheme}")
                return 0
            continue

        print(f"{port}|free")
        return 0

    print("|unavailable")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
