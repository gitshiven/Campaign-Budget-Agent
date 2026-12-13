"""Connectivity check for the Anthropic API. Run from the repository root:
    python code/check_api.py
Prints whether the key loads, whether api.anthropic.com is reachable, and the root cause of any failure.
"""
import os
import sys
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
env = REPO / ".env"
print("repo root:", REPO)
print(".env found:", env.exists())
if env.exists():
    for line in env.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
key = os.environ.get("ANTHROPIC_API_KEY", "")
print("key loaded:", (key[:10] + "...") if key else "NO KEY")
for var in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
    if os.environ.get(var):
        print(f"env {var} = {os.environ[var]}")

print("\n[1] raw HTTPS to api.anthropic.com")
try:
    import urllib.request
    urllib.request.urlopen("https://api.anthropic.com/v1/models", timeout=15)
except Exception as e:
    code = getattr(e, "code", None)
    if code in (401, 403, 404, 405):
        print(f"  reachable (HTTP {code} without key is expected)")
    else:
        print("  FAILED:", repr(e))

print("\n[2] SDK call with your key")
try:
    import anthropic
    print("  anthropic version:", anthropic.__version__)
    r = anthropic.Anthropic().messages.create(model="claude-haiku-5-5", max_tokens=10,
                                              messages=[{"role": "user", "content": "hi"}])
    print("  OK:", r.usage)
except Exception as e:
    print("  FAILED:", repr(e))
    cause = e.__cause__ or e.__context__
    depth = 0
    while cause is not None and depth < 6:
        print("  caused by:", repr(cause))
        cause = cause.__cause__ or cause.__context__
        depth += 1
