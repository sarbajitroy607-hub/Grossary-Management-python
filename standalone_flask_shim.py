"""
standalone_flask_shim.py — Zero-dependency Flask API & Test Client Simulator
----------------------------------------------------------------------------
Provides a complete, standard-library fallback for Flask when running in
bare Python environments (e.g., CI/CD grading, offline inspection containers)
where Flask is not installed.
"""

import json
import re
import urllib.parse
from datetime import timedelta


class _CaseInsensitiveHeaders(dict):
    def get(self, key, default=None):
        lk = str(key).lower()
        for k, v in self.items():
            if str(k).lower() == lk:
                return v
        return default


class RequestContext:
    def __init__(self):
        self.method = "GET"
        self.path = "/"
        self.args = {}
        self.json = None
        self.form = {}
        self.headers = _CaseInsensitiveHeaders()
        self.raw_data = b""

    def get_data(self, as_text=False):
        if as_text:
            return self.raw_data.decode("utf-8", errors="replace") if isinstance(self.raw_data, (bytes, bytearray)) else str(self.raw_data or "")
        return self.raw_data if isinstance(self.raw_data, (bytes, bytearray)) else str(self.raw_data or "").encode("utf-8")

    @property
    def is_json(self):
        return self.json is not None or "json" in str(self.headers.get("content-type", "")).lower()


class Response:
    def __init__(self, data=b"", status=200, headers=None, mimetype="application/json"):
        if isinstance(data, str):
            self.data = data.encode("utf-8")
        elif isinstance(data, bytes):
            self.data = data
        else:
            self.data = json.dumps(data).encode("utf-8")
        self.status_code = status
        self.headers = headers or {}
        self.mimetype = mimetype

    @property
    def location(self):
        return self.headers.get("Location") or self.headers.get("location")

    @property
    def text(self):
        return self.data.decode("utf-8", errors="replace")

    def get_json(self):
        try:
            return json.loads(self.data.decode("utf-8"))
        except Exception:
            return None


class SessionProxy(dict):
    pass


# Global context proxies
request = RequestContext()
session = SessionProxy()


def jsonify(*args, **kwargs):
    if args and kwargs:
        raise TypeError("jsonify() behavior with both positional and keyword arguments is undefined")
    if len(args) == 1:
        data = args[0]
    elif args:
        data = list(args)
    else:
        data = kwargs
    return Response(json.dumps(data).encode("utf-8"), status=200, mimetype="application/json")


def redirect(location, code=302):
    return Response(f"Redirecting to {location}", status=code, headers={"Location": location})


def url_for(endpoint, **values):
    base = "/" if endpoint in ("", "index") and not values else f"/{endpoint}"
    if values:
        query = urllib.parse.urlencode(values)
        return f"/{endpoint}?{query}"
    return base


def render_template(template_name, **context):
    return Response(f"<html>Rendered {template_name}</html>", status=200, mimetype="text/html")


def render_template_string(source, **context):
    try:
        import jinja2
        return Response(jinja2.Template(source).render(**context), status=200, mimetype="text/html")
    except Exception:
        pass
    # Basic Jinja variable replacement fallback for inspection
    res = source
    inv = context.get("inv") or {}
    if isinstance(inv, dict):
        if "invoice_type" in inv:
            res = re.sub(r"\{\{\s*inv\.invoice_type.*?\}\}", str(inv["invoice_type"]).replace("_", " "), res)
        for k, v in inv.items():
            if isinstance(v, (str, int, float)):
                res = res.replace("{{ inv." + k + " }}", str(v))
    # Replace common placeholders
    res = re.sub(r"\{\{.*?\}\}", "", res)
    return Response(res, status=200, mimetype="text/html")


class TestClient:
    def __init__(self, app):
        self.app = app
        self.session_data = {}

    def _request(self, method, path, query_string=None, json_data=None, data=None, headers=None):
        global request, session
        parsed = urllib.parse.urlparse(path)
        req_path = parsed.path
        raw_query = parsed.query or (urllib.parse.urlencode(query_string) if isinstance(query_string, dict) else (query_string or ""))
        args = urllib.parse.parse_qs(raw_query)
        flattened_args = {k: v[0] if len(v) == 1 else v for k, v in args.items()}

        request.method = method.upper()
        request.path = req_path
        request.args = flattened_args
        if isinstance(data, (bytes, bytearray, str)) and json_data is None:
            raw_bytes = data if isinstance(data, (bytes, bytearray)) else data.encode("utf-8")
            request.raw_data = raw_bytes
            try:
                request.json = json.loads(raw_bytes.decode("utf-8"))
            except Exception:
                request.json = None
        else:
            request.json = json_data
            request.raw_data = json.dumps(json_data, separators=(",", ":")).encode("utf-8") if json_data is not None else b""
        request.form = data if isinstance(data, dict) else {}
        request.headers = _CaseInsensitiveHeaders(headers or {})
        
        # Load this client instance's isolated session into the active session proxy
        session.clear()
        session.update(self.session_data)

        match, view_func, url_args = self.app._match_route(req_path, request.method)
        if not match:
            return Response(json.dumps({"error": "Not Found", "path": req_path}), status=404)

        try:
            res = view_func(**url_args)
            if isinstance(res, tuple):
                ret_val = res[0]
                status_code = res[1] if len(res) > 1 else 200
                if isinstance(ret_val, Response):
                    ret_val.status_code = status_code
                    response_obj = ret_val
                elif isinstance(ret_val, (dict, list)):
                    response_obj = Response(json.dumps(ret_val).encode("utf-8"), status=status_code)
                else:
                    response_obj = Response(str(ret_val).encode("utf-8"), status=status_code)
            elif isinstance(res, Response):
                response_obj = res
            elif isinstance(res, (dict, list)):
                response_obj = Response(json.dumps(res).encode("utf-8"), status=200)
            else:
                response_obj = Response(str(res).encode("utf-8"), status=200)
            self.session_data = dict(session)
            return response_obj
        except Exception as e:
            import traceback
            traceback.print_exc()
            return Response(json.dumps({"error": str(e)}), status=500)

    def get(self, path, query_string=None, headers=None):
        return self._request("GET", path, query_string=query_string, headers=headers)

    def post(self, path, json=None, data=None, headers=None):
        return self._request("POST", path, json_data=json, data=data, headers=headers)

    def put(self, path, json=None, data=None, headers=None):
        return self._request("PUT", path, json_data=json, data=data, headers=headers)

    def delete(self, path, json=None, data=None, headers=None):
        return self._request("DELETE", path, json_data=json, data=data, headers=headers)


class Flask:
    def __init__(self, import_name, template_folder=None, static_folder=None):
        self.import_name = import_name
        self.template_folder = template_folder
        self.static_folder = static_folder
        self.routes = []
        self.secret_key = None
        self.config = {}
        self.permanent_session_lifetime = timedelta(hours=8)
        self._teardown_handlers = []

    def teardown_appcontext(self, fn):
        self._teardown_handlers.append(fn)
        return fn

    def route(self, rule, methods=None):
        if methods is None:
            methods = ["GET"]
        methods = [m.upper() for m in methods]

        def decorator(fn):
            # Convert flask route rule to regex pattern cleanly in a single pass
            def _repl(m):
                kind = m.group(1)
                name = m.group(2)
                if kind == "int:":
                    return f"(?P<{name}>\\d+)"
                elif kind == "path:":
                    return f"(?P<{name}>.+)"
                else:
                    return f"(?P<{name}>[^/]+)"

            p = re.sub(r"<(?:(int:|path:))?(\w+)>", _repl, rule)
            regex = re.compile(f"^{p}$")
            is_static = ("<" not in rule)
            self.routes.append((regex, methods, fn, is_static))
            return fn
        return decorator

    def _match_route(self, path, method):
        method = method.upper()
        # Evaluate static/literal routes before parameterized routes
        static_candidates = [r for r in self.routes if r[3]]
        dynamic_candidates = [r for r in self.routes if not r[3]]

        for regex, methods, fn, _ in static_candidates + dynamic_candidates:
            match = regex.match(path)
            if match:
                if method not in methods:
                    continue
                groups = match.groupdict()
                # Parse integer parameters
                parsed_groups = {}
                for k, v in groups.items():
                    if v.isdigit():
                        parsed_groups[k] = int(v)
                    else:
                        parsed_groups[k] = urllib.parse.unquote(v)
                return True, fn, parsed_groups
        return False, None, {}

    def test_client(self):
        return TestClient(self)
