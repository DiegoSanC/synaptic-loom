"""Wave u's HTTP client, standard library only: it runs on the server image's interpreter.

It runs in two places: in a client container on the node's network, which reaches the
server through the ingress controller, and in the server's own container, where it talks
to 127.0.0.1:8080.

argv[1]: a JSON list of steps ``{"url", "method"?, "token"?, "headers"?, "body"?}``.
Env ``LOOM_CA``: the PEM that https certificates are verified against.
Prints one JSON list with one ``{"status", "body"}`` per step, or ``{"error"}`` when no
response came. Redirects are not followed.
"""
import json
import os
import ssl
import sys
import urllib.error
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


handlers = [NoRedirect]
if os.environ.get("LOOM_CA"):
    context = ssl.create_default_context(cadata=os.environ["LOOM_CA"])
    handlers.append(urllib.request.HTTPSHandler(context=context))
opener = urllib.request.build_opener(*handlers)

results = []
for step in json.loads(sys.argv[1]):
    data = json.dumps(step["body"]).encode() if "body" in step else None
    request = urllib.request.Request(step["url"], data=data, method=step.get("method", "GET"),
                                     headers=step.get("headers", {}))
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if step.get("token"):
        request.add_header("Authorization", f"Bearer {step['token']}")
    try:
        with opener.open(request, timeout=step.get("timeout", 10)) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except OSError as exc:
        results.append({"error": str(exc)})
        continue
    try:
        body = json.loads(raw)
    except ValueError:
        body = raw.decode(errors="replace")
    results.append({"status": status, "body": body})
print(json.dumps(results))
