"""Tools an agent may call. Each one is gated by a capability the phone's owner
switched on when starting the worker; `calc` is always safe."""
import ast
import ipaddress
import json
import operator
import socket
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
        ast.Pow: operator.pow}
_UN = {ast.USub: operator.neg, ast.UAdd: operator.pos}
_FUNCS = {"sum": sum, "max": max, "min": min, "len": len, "abs": abs, "round": round,
          "sorted": sorted, "int": int, "float": float, "str": str}
_METHODS = {"count", "upper", "lower", "strip", "replace", "split", "index",
            "startswith", "endswith"}


def safe_eval(expr):
    """Arithmetic, lists and a few string methods. No names, no attributes beyond
    the whitelist, no way to reach the interpreter."""
    if len(expr) > 4000:
        raise ValueError("expression too long")

    def ev(n):
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float, str, bool)):
            return n.value
        if isinstance(n, (ast.List, ast.Tuple)):
            return [ev(e) for e in n.elts]
        if isinstance(n, ast.UnaryOp) and type(n.op) in _UN:
            return _UN[type(n.op)](ev(n.operand))
        if isinstance(n, ast.BinOp) and type(n.op) in _BIN:
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and (abs(b) > 64 or abs(a) > 10 ** 6):
                raise ValueError("power too large")
            if isinstance(n.op, ast.Mult) and (isinstance(a, (str, list)) or
                                               isinstance(b, (str, list))):
                raise ValueError("sequence repetition not allowed")
            return _BIN[type(n.op)](a, b)
        if isinstance(n, ast.Subscript):
            v, s = ev(n.value), n.slice
            if isinstance(s, ast.Slice):
                return v[slice(*(ev(x) if x else None for x in (s.lower, s.upper, s.step)))]
            return v[ev(s)]
        if isinstance(n, ast.Call) and not n.keywords:
            args = [ev(a) for a in n.args]
            if isinstance(n.func, ast.Name) and n.func.id in _FUNCS:
                return _FUNCS[n.func.id](*args)
            if isinstance(n.func, ast.Attribute) and n.func.attr in _METHODS:
                obj = ev(n.func.value)
                if isinstance(obj, str):
                    return getattr(obj, n.func.attr)(*args)
        raise ValueError(f"not allowed: {type(n).__name__}")

    return ev(ast.parse(expr.strip(), mode="eval").body)


def tool_calc(args, caps):
    return str(safe_eval(str(args.get("expr", ""))))


def tool_python(args, caps):
    if "code" not in caps:
        return "ERROR: this phone does not allow running code"
    with tempfile.TemporaryDirectory() as d:
        try:
            p = subprocess.run([sys.executable, "-I", "-c", str(args.get("code", ""))],
                               capture_output=True, text=True, timeout=60, cwd=d)
            return (p.stdout + ("\n[stderr] " + p.stderr if p.stderr else ""))[-4000:]
        except subprocess.TimeoutExpired:
            return "ERROR: timed out after 60s"


def _public_host(host):
    try:
        for res in socket.getaddrinfo(host, None):
            ip = ipaddress.ip_address(res[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return False
        return True
    except Exception:
        return False


def tool_http_get(args, caps):
    if "net" not in caps:
        return "ERROR: this phone does not allow web access"
    url = str(args.get("url", ""))
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return "ERROR: only http(s) URLs"
    if not _public_host(u.hostname):  # an agent must not poke around your home network
        return "ERROR: private or unresolvable address"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "droidhive/0.1"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read(200_000).decode("utf-8", "replace")[:20000]
    except Exception as e:
        return f"ERROR: {e}"


TOOLS = {
    "calc": (tool_calc, '{"tool":"calc","args":{"expr":"<arithmetic, sum([..]), \'text\'.count(\'a\')>"}}'),
    "python": (tool_python, '{"tool":"python","args":{"code":"<python source; print the result>"}}'),
    "http_get": (tool_http_get, '{"tool":"http_get","args":{"url":"https://..."}}'),
}
DELEGATE_DOC = ('{"tool":"delegate","args":{"tasks":["<self-contained sub-task>", ...]}} '
                "(runs the sub-tasks in parallel on other phones and returns their answers)")


def run_tool(name, args, enabled, caps):
    if name not in enabled or name not in TOOLS:
        return f"ERROR: unknown tool {name}"
    try:
        return str(TOOLS[name][0](args if isinstance(args, dict) else {}, caps))
    except Exception as e:
        return f"ERROR: {e}"


def protocol_block(enabled):
    lines = ["Reply with exactly one JSON object and nothing else.",
             'To finish: {"final": <your answer>}']
    for t in enabled:
        if t in TOOLS:
            lines.append("To use a tool: " + TOOLS[t][1])
        elif t == "delegate":
            lines.append("To split the work: " + DELEGATE_DOC)
    lines.append("After a tool call you will receive a message starting with TOOL_RESULT.")
    return "\n".join(lines)


def parse_action(text):
    """Find the first JSON object carrying 'final' or 'tool'. Anything else is
    treated as a plain-text final answer, so sloppy models still terminate."""
    dec = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            obj, _ = dec.raw_decode(text[i:])
            if isinstance(obj, dict) and ("final" in obj or "tool" in obj):
                return obj
        except ValueError:
            pass
        i = text.find("{", i + 1)
    return {"final": text.strip()}
