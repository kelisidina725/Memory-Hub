"""Shared chat-model access for memory-hub AI jobs.

Providers/models end up in one catalog:
- magpie snapshot: ~/.config/magpie/providers.json + its local gateway /v1/models
  imported into memory-hub/providers.json (no keys copied);
- custom providers: manually configured in the panel, stored in
  memory-hub/custom_providers.json (with their own key/base URL/protocol/models),
  with model lists fetched from the provider's /models endpoint (magpie-style).

Calls for magpie providers go through the local magpie gateway
(OpenAI-compatible /v1/chat/completions, model id = "provider/model"), which
supports every imported provider including Anthropic-native ones and keeps
magpie's routing/rate limits; if the gateway is unreachable, providers with a
native OpenAI-compatible chat URL fall back to a direct call. Calls for custom
providers always go directly to their own endpoint (chat or anthropic).
"""
import hashlib
import json
import os
import re
import threading
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import paths

MAGPIE_DIR = paths.env_path("MAGPIE_HOME", default=os.path.join(paths.config_home(), "magpie"))
PROVIDERS = os.path.join(MAGPIE_DIR, "providers.json")
GATEWAY_INFO = os.path.join(MAGPIE_DIR, "gateway.json")
DEFAULT_GATEWAY = "127.0.0.1:3425"
CATALOG_PATH = os.path.join(paths.BASE, "providers.json")
CUSTOM_PATH = os.path.join(paths.BASE, "custom_providers.json")
DEFAULT_MODELS = {"deepseek": ["deepseek-chat", "deepseek-reasoner"]}
CUSTOM_PROTOCOLS = ("chat", "anthropic")

_IMPORT_LOCK = threading.Lock()
_CUSTOM_LOCK = threading.Lock()
_CAT_CACHE = {"key": None, "data": None}
_CUSTOM_CACHE = {"key": None, "data": None}
_FAIL_UNTIL = 0.0

# HTTP statuses that are worth retrying (rate limits, gateway/upstream hiccups, timeouts).
_RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529}


class ChatError(RuntimeError):
    """Chat-call failure carrying status / retry hints for caller-side backoff and breakers."""

    def __init__(self, message, status=None, retry_after=None, retryable=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        if retryable is None:
            retryable = (status in _RETRYABLE_STATUS) if status is not None else False
        self.retryable = bool(retryable)


def _retry_after_of(e):
    """Parse a Retry-After header (seconds or HTTP date) into a delay in seconds."""
    try:
        raw = str((e.headers or {}).get("Retry-After", "") or "").strip()
    except Exception:
        raw = ""
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt is not None:
            return max(0.0, dt.timestamp() - time.time())
    except Exception:
        pass
    return None


def _http_chat_error(prefix, e):
    try:
        detail = e.read()[:240].decode("utf-8", "replace")
    except Exception:
        detail = ""
    return ChatError(f"{prefix} HTTP {e.code}: {detail}", status=e.code, retry_after=_retry_after_of(e))


def _magpie_providers():
    try:
        with open(PROVIDERS, encoding="utf-8") as f:
            d = json.load(f)
        return d.get("providers") or []
    except Exception:
        return []


def _usable(p):
    return bool(not p.get("off") and p.get("key") and (p.get("chat") or p.get("anthropic")))


def _gateway_addr():
    try:
        with open(GATEWAY_INFO, encoding="utf-8") as f:
            addr = str((json.load(f) or {}).get("addr") or "").strip()
        if addr:
            return addr
    except Exception:
        pass
    return DEFAULT_GATEWAY


def _gateway_catalog(addr, timeout=2.5):
    """Map provider id -> models currently exposed by magpie's local gateway."""
    req = Request(f"http://{addr}/v1/models", headers={"accept": "application/json"})
    with urlopen(req, timeout=timeout) as r:
        data = json.load(r)
    out = {}
    for m in data.get("data") or []:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "")
        pid = str(m.get("owned_by") or "")
        if not mid or not pid or not mid.startswith(pid + "/"):
            continue
        model = mid[len(pid) + 1:]
        out.setdefault(pid, []).append(
            {"model": model, "name": str(m.get("display_name") or m.get("name") or model)})
    return out


def import_from_magpie():
    """Import providers + their available models from magpie into memory-hub/providers.json."""
    global _FAIL_UNTIL
    with _IMPORT_LOCK:
        provs = _magpie_providers()
        if not provs:
            raise RuntimeError(f"magpie providers.json not found or empty: {PROVIDERS}")
        addr = _gateway_addr()
        gw, gw_err = None, ""
        try:
            gw = _gateway_catalog(addr)
        except Exception as e:
            gw_err = f"{type(e).__name__}: {e}"[:200]
        providers = []
        for p in provs:
            if not _usable(p):
                continue
            pid = str(p.get("id") or "")
            if not pid:
                continue
            raw_models = (gw or {}).get(pid) or []
            if not raw_models:
                raw_models = [{"model": str(m), "name": ""}
                              for m in (p.get("models") or DEFAULT_MODELS.get(pid) or [])
                              if isinstance(m, str) and m]
            seen, models = set(), []
            for m in raw_models:
                if not m["model"] or m["model"] in seen:
                    continue
                seen.add(m["model"])
                models.append({"model": m["model"], "name": m.get("name") or ""})
            if not models:
                continue
            providers.append({
                "id": pid, "name": p.get("name") or pid,
                "chat": p.get("chat") or "", "anthropic": p.get("anthropic") or "",
                "baseAPI": p.get("baseAPI") or "", "models": models,
            })
        if not providers:
            raise RuntimeError("no usable provider/model found in magpie config")
        cat = {
            "imported_at": datetime.now().isoformat(timespec="seconds"),
            "source": PROVIDERS, "gateway": addr,
            "gateway_models": gw is not None, "gateway_error": gw_err,
            "providers": providers,
        }
        tmp = CATALOG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cat, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CATALOG_PATH)
        _CAT_CACHE.update(key=None, data=None)
        _FAIL_UNTIL = 0.0
        return {"imported_at": cat["imported_at"], "providers": len(providers),
                "models": sum(len(p["models"]) for p in providers),
                "gateway": addr, "gateway_ok": gw is not None, "gateway_error": gw_err}


def _norm_base(url):
    u = str(url or "").strip().rstrip("/")
    if not u:
        return ""
    if not re.match(r"^https?://", u, re.I):
        u = "https://" + u
    return u


def _mask_key(k):
    k = str(k or "")
    if not k:
        return ""
    if len(k) <= 8:
        return "•" * len(k)
    return k[:4] + "…" + k[-4:]


def _load_custom():
    try:
        mtime = os.path.getmtime(CUSTOM_PATH)
    except OSError:
        return []
    key = (CUSTOM_PATH, mtime)
    if _CUSTOM_CACHE["key"] == key and isinstance(_CUSTOM_CACHE["data"], list):
        return _CUSTOM_CACHE["data"]
    try:
        with open(CUSTOM_PATH, encoding="utf-8") as f:
            d = json.load(f)
        items = d.get("providers") if isinstance(d, dict) else None
        out = [p for p in (items or []) if isinstance(p, dict) and p.get("id")]
    except Exception:
        out = []
    _CUSTOM_CACHE.update(key=key, data=out)
    return out


def _save_custom(items):
    tmp = CUSTOM_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"providers": items}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CUSTOM_PATH)
    _CUSTOM_CACHE.update(key=None, data=None)


def _public_custom(p):
    return {"id": p.get("id") or "", "name": p.get("name") or p.get("id") or "",
            "api": p.get("api") if p.get("api") in CUSTOM_PROTOCOLS else "chat",
            "base_url": p.get("base_url") or "",
            "key_masked": _mask_key(p.get("key")), "has_key": bool(p.get("key")),
            "models": list(p.get("models") or []),
            "created_at": p.get("created_at") or "", "updated_at": p.get("updated_at") or ""}


def custom_providers_public():
    return [_public_custom(p) for p in _load_custom()]


def custom_secret_key(pid):
    rec = next((x for x in _load_custom() if x.get("id") == str(pid or "")), None)
    return (rec or {}).get("key") or ""


def _models_of(payload):
    raw = payload.get("models")
    if isinstance(raw, str):
        parts = re.split(r"[\r\n,;，；]+", raw)
    elif isinstance(raw, (list, tuple)):
        parts = [str(x) for x in raw]
    else:
        parts = []
    out, seen = [], set()
    for m in parts:
        m = m.strip()
        if m and m not in seen:
            seen.add(m)
            out.append(m)
    return out


def _slug(name):
    s = str(name or "").strip().lower()
    if re.search(r"[^\x00-\x7f]", s):
        return ""  # non-ASCII names get a stable "custom-<hash>" id instead
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:32]


def save_custom_provider(payload):
    """Create or update a manually configured provider. Empty key on edit keeps the stored key."""
    payload = payload or {}
    name = str(payload.get("name") or "").strip()[:60]
    api = str(payload.get("api") or "chat").strip().lower()
    if api not in CUSTOM_PROTOCOLS:
        raise ValueError("协议只支持 chat（OpenAI 兼容）或 anthropic")
    base = _norm_base(payload.get("base_url"))
    if not base:
        raise ValueError("Base URL 不能为空")
    if not re.match(r"^https?://[^/\s]+", base, re.I):
        raise ValueError("Base URL 格式不正确，应形如 https://api.example.com/v1")
    models = _models_of(payload)
    pid = str(payload.get("id") or "").strip()
    with _CUSTOM_LOCK:
        items = [dict(x) for x in _load_custom()]
        imported_ids = {str(p.get("id") or "") for p in (_load_catalog().get("providers") or [])}
        existing = next((x for x in items if x.get("id") == pid), None) if pid else None
        if existing:
            name = name or existing.get("name") or pid
            new_key = str(payload.get("key") or "").strip()
            key = new_key or existing.get("key") or ""
        else:
            if not name:
                raise ValueError("名称不能为空")
            key = str(payload.get("key") or "").strip()
            if pid:
                if pid in imported_ids:
                    raise ValueError(f"供应商 id 与 magpie 导入的供应商冲突：{pid}")
                if any(x.get("id") == pid for x in items):
                    raise ValueError(f"供应商 id 已存在：{pid}")
            else:
                stem = _slug(name) or ("custom-" + hashlib.md5(name.encode("utf-8")).hexdigest()[:6])
                pid = stem
                n = 2
                while pid in imported_ids or any(x.get("id") == pid for x in items):
                    pid = f"{stem}-{n}"
                    n += 1
        if not models:
            raise ValueError("模型列表不能为空；可先点「拉取模型」再保存")
        now = datetime.now().isoformat(timespec="seconds")
        rec = existing or {"id": pid, "created_at": now}
        rec.update({"id": pid, "name": name, "api": api, "base_url": base,
                    "key": key, "models": models[:500], "updated_at": now})
        if existing:
            items = [rec if x.get("id") == pid else x for x in items]
        else:
            items.append(rec)
        _save_custom(items)
        return _public_custom(rec)


def delete_custom_provider(pid):
    pid = str(pid or "").strip()
    if not pid:
        raise ValueError("缺少供应商 id")
    with _CUSTOM_LOCK:
        items = list(_load_custom())
        keep = [x for x in items if x.get("id") != pid]
        if len(keep) == len(items):
            raise ValueError(f"自定义供应商不存在：{pid}")
        _save_custom(keep)
    return {"deleted": pid}


def _openai_url(base, leaf):
    b = base.rstrip("/")
    if b.endswith("/" + leaf):
        return b
    return b + "/" + leaf


def _anthropic_url(base, leaf):
    b = base.rstrip("/")
    if b.endswith("/v1/" + leaf):
        return b
    if b.endswith("/v1"):
        return b + "/" + leaf
    return b + "/v1/" + leaf


def _model_ids(obj):
    items = None
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        for k in ("data", "models", "result", "list"):
            v = obj.get(k)
            if isinstance(v, list):
                items = v
                break
            if isinstance(v, dict):
                for k2 in ("models", "data", "list"):
                    if isinstance(v.get(k2), list):
                        items = v[k2]
                        break
                if items is not None:
                    break
    seen, out, names = set(), [], {}
    for it in items or []:
        if isinstance(it, str):
            mid, nm = it.strip(), ""
        elif isinstance(it, dict):
            mid = str(it.get("id") or it.get("model") or it.get("name") or "").strip()
            nm = str(it.get("display_name") or it.get("name") or "").strip()
        else:
            continue
        if not mid or mid in seen:
            continue
        seen.add(mid)
        out.append(mid)
        if nm and nm != mid:
            names[mid] = nm
    return out, names


def _candidate_urls(api, base):
    b = base.rstrip("/")
    if api == "anthropic":
        b = re.sub(r"/v1/messages$", "", b) if b.endswith("/v1/messages") else (b[:-3] if b.endswith("/messages") else b)
        urls = [_anthropic_url(b, "models"), b + "/models"]
    else:
        b = re.sub(r"/chat/completions$", "", b)
        if b.endswith("/v1"):
            urls = [b + "/models", b[:-3] + "/models"]
        else:
            urls = [b + "/models", b + "/v1/models"]
    out = []
    for u in urls:
        if u not in out:
            out.append(u)
    return out


def _auth_attempts(api, key):
    if not key:
        return [{}]
    if api == "anthropic":
        return [{"x-api-key": key, "anthropic-version": "2023-06-01"},
                {"Authorization": "Bearer " + key}]
    return [{"Authorization": "Bearer " + key},
            {"x-api-key": key, "anthropic-version": "2023-06-01"}]


def fetch_models(api, base_url, key="", timeout=15):
    """Fetch upstream model ids (magpie-style): GET /models with bearer / x-api-key."""
    api = api if api in CUSTOM_PROTOCOLS else "chat"
    base = _norm_base(base_url)
    if not base:
        raise ValueError("Base URL 不能为空")
    errors = []
    for url in _candidate_urls(api, base):
        for hdr in _auth_attempts(api, key):
            try:
                req = Request(url, headers={"accept": "application/json", **hdr})
                with urlopen(req, timeout=timeout) as r:
                    raw = r.read(4 * 1024 * 1024)
                    status = r.status
                try:
                    data = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    errors.append(f"{url}: 返回不是 JSON（HTTP {status}）")
                    continue
                models, names = _model_ids(data)
                if not models:
                    errors.append(f"{url}: 响应中没有模型列表")
                    continue
                return {"models": models, "names": names, "endpoint": url,
                        "count": len(models), "protocol": api}
            except HTTPError as e:
                detail = e.read()[:200].decode("utf-8", "replace").strip().replace("\n", " ")
                errors.append(f"{url}: HTTP {e.code} {detail[:100]}")
                continue
            except URLError as e:
                errors.append(f"{url}: {getattr(e, 'reason', e)}")
                break
            except Exception as e:
                errors.append(f"{url}: {type(e).__name__}: {e}")
                break
    raise RuntimeError("拉取模型失败：" + "；".join(errors[:4]))


def _load_catalog():
    global _FAIL_UNTIL
    try:
        mtime = os.path.getmtime(CATALOG_PATH)
    except OSError:
        if time.time() < _FAIL_UNTIL:
            return {"providers": []}
        try:
            import_from_magpie()
            mtime = os.path.getmtime(CATALOG_PATH)
        except Exception:
            _FAIL_UNTIL = time.time() + 30
            return {"providers": []}
    key = (CATALOG_PATH, mtime)
    if _CAT_CACHE["key"] == key and isinstance(_CAT_CACHE["data"], dict):
        return _CAT_CACHE["data"]
    try:
        with open(CATALOG_PATH, encoding="utf-8") as f:
            cat = json.load(f)
        if not isinstance(cat, dict) or not isinstance(cat.get("providers"), list):
            cat = {"providers": []}
    except Exception:
        cat = {"providers": []}
    _CAT_CACHE.update(key=key, data=cat)
    return cat


def _all_providers():
    """magpie-imported providers plus user-defined custom providers."""
    provs = [dict(p) for p in (_load_catalog().get("providers") or [])]
    ids = {str(p.get("id") or "") for p in provs}
    for c in _load_custom():
        cid = str(c.get("id") or "")
        if not cid or cid in ids:
            continue
        models = [{"model": str(m), "name": ""} for m in (c.get("models") or []) if str(m).strip()]
        if not models:
            continue
        api = c.get("api") if c.get("api") in CUSTOM_PROTOCOLS else "chat"
        base = c.get("base_url") or ""
        provs.append({"id": cid, "name": c.get("name") or cid, "custom": True,
                      "protocol": api, "base_url": base, "key": c.get("key") or "",
                      "chat": base if api == "chat" else "",
                      "anthropic": base if api == "anthropic" else "",
                      "models": models})
    return provs


def _load_catalog():
    global _FAIL_UNTIL
    try:
        mtime = os.path.getmtime(CATALOG_PATH)
    except OSError:
        if time.time() < _FAIL_UNTIL:
            return {"providers": []}
        try:
            import_from_magpie()
            mtime = os.path.getmtime(CATALOG_PATH)
        except Exception:
            _FAIL_UNTIL = time.time() + 30
            return {"providers": []}
    key = (CATALOG_PATH, mtime)
    if _CAT_CACHE["key"] == key and isinstance(_CAT_CACHE["data"], dict):
        return _CAT_CACHE["data"]
    try:
        with open(CATALOG_PATH, encoding="utf-8") as f:
            cat = json.load(f)
        if not isinstance(cat, dict) or not isinstance(cat.get("providers"), list):
            cat = {"providers": []}
    except Exception:
        cat = {"providers": []}
    _CAT_CACHE.update(key=key, data=cat)
    return cat


def catalog_info():
    cat = _load_catalog()
    provs = cat.get("providers") or []
    custom = _load_custom()
    return {"imported_at": cat.get("imported_at") or "", "source": cat.get("source") or "",
            "gateway": cat.get("gateway") or _gateway_addr(),
            "gateway_models": bool(cat.get("gateway_models")),
            "gateway_error": cat.get("gateway_error") or "",
            "providers": len(provs),
            "models": sum(len(p.get("models") or []) for p in provs),
            "custom_providers": len(custom),
            "custom_models": sum(len(p.get("models") or []) for p in custom)}


def available_providers():
    """[{"id","name","models":[{"id":"provider/model","model","name"}]}] for UI selection."""
    out = []
    for p in _all_providers():
        pid = str(p.get("id") or "")
        models = []
        for m in p.get("models") or []:
            model = str(m.get("model") or "")
            if not pid or not model:
                continue
            models.append({"id": f"{pid}/{model}", "provider": pid,
                           "provider_name": p.get("name") or pid,
                           "model": model, "name": m.get("name") or model})
        if models:
            custom = bool(p.get("custom"))
            out.append({"id": pid, "name": p.get("name") or pid,
                        "api": "custom" if custom else ("gateway" if p.get("anthropic") or p.get("chat") else ""),
                        "custom": custom,
                        "protocol": p.get("protocol") or "",
                        "base_url": p.get("base_url") or "",
                        "has_chat": bool(p.get("chat")), "models": models})
    return out


def available_models():
    """Chat models a job can be sent to, as [{"id": "provider/model", ...}]."""
    out = []
    for prov in available_providers():
        for m in prov["models"]:
            out.append({**m, "provider": prov["id"], "name": prov["name"]})
    return out


def resolve(spec):
    """Resolve "provider/model" (empty = auto) to the catalog entry plus model."""
    spec = (spec or "").strip()
    provs = _all_providers()
    if not spec:
        p = next((x for x in provs if x.get("id") == "deepseek"), None) or (provs[0] if provs else None)
        if not p or not p.get("models"):
            raise RuntimeError("no model imported; import magpie providers first or add a custom provider")
        spec = f"{p['id']}/{p['models'][0]['model']}"
    pid, sep, model = spec.partition("/")
    p = next((x for x in provs if x.get("id") == pid), None)
    if not sep or not model or not p:
        raise RuntimeError(f"provider/model not available: {spec!r}")
    if model not in [x.get("model") for x in p.get("models") or []]:
        raise RuntimeError(f"provider/model not available: {spec!r}")
    return {**p, "spec": spec, "model": model}


def config_model():
    try:
        with open(os.path.join(paths.BASE, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        return ((cfg.get("tidy") or {}).get("model") or "").strip()
    except Exception:
        return ""


def current_spec():
    return (os.environ.get("MEMORY_HUB_MODEL") or config_model()).strip()


def _post_json(url, body, headers, timeout):
    req = Request(url, data=json.dumps(body).encode("utf-8"), headers=headers)
    with urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _choice_text(data):
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("model returned no choices")
    content = (choices[0].get("message") or {}).get("content")
    if isinstance(content, list):
        content = "".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
    return content or ""


def _is_conn_refused(e):
    reason = getattr(e, "reason", None)
    return isinstance(reason, ConnectionRefusedError) or isinstance(e, ConnectionRefusedError)


def _chat_direct(m, messages, max_tokens, timeout):
    """Fallback for chat-capable providers when magpie's gateway is not running."""
    live = next((p for p in _magpie_providers() if p.get("id") == m.get("id")), None)
    chat_url = (live or {}).get("chat") or m.get("chat") or ""
    key = (live or {}).get("key") or ""
    if not chat_url or not key or (live or {}).get("off"):
        raise RuntimeError(
            f"magpie gateway unreachable and provider {m.get('id')!r} has no direct OpenAI-compatible chat endpoint")
    body = {"model": m["model"], "messages": messages, "temperature": 0, "max_tokens": max_tokens}
    try:
        data = _post_json(chat_url.rstrip("/") + "/chat/completions", body,
                          {"Content-Type": "application/json", "Authorization": "Bearer " + key}, timeout)
    except HTTPError as e:
        raise _http_chat_error(m["spec"], e) from None
    return _choice_text(data)


def _anthropic_text(data):
    content = data.get("content")
    if isinstance(content, str):
        return content
    parts = []
    for c in content or []:
        if isinstance(c, dict) and c.get("type") == "text":
            parts.append(str(c.get("text") or ""))
    return "".join(parts)


def _chat_custom(m, messages, max_tokens, timeout):
    """Direct call to a user-defined provider (own base URL and key, no magpie gateway)."""
    base = _norm_base(m.get("base_url") or m.get("chat") or m.get("anthropic"))
    key = str(m.get("key") or "")
    api = m.get("protocol") if m.get("protocol") in CUSTOM_PROTOCOLS else "chat"
    label = m.get("name") or m.get("id")
    try:
        if api == "anthropic":
            url = _anthropic_url(base, "messages")
            system = "\n".join(x["content"] for x in messages if x.get("role") == "system")
            user = "\n".join(x["content"] for x in messages if x.get("role") == "user")
            body = {"model": m["model"], "max_tokens": max(1, int(max_tokens)), "temperature": 0,
                    "messages": [{"role": "user", "content": user}]}
            if system:
                body["system"] = system
            headers = {"Content-Type": "application/json", "anthropic-version": "2023-06-01"}
            if key:
                headers["x-api-key"] = key
            data = _post_json(url, body, headers, timeout)
            text = _anthropic_text(data)
            if not text:
                raise RuntimeError(f"custom provider {label} returned no text")
            return text
        url = _openai_url(base, "chat/completions")
        body = {"model": m["model"], "messages": messages, "temperature": 0, "max_tokens": max_tokens}
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        data = _post_json(url, body, headers, timeout)
        return _choice_text(data)
    except HTTPError as e:
        raise _http_chat_error(f"{label} {m['spec']}", e) from None
    except URLError as e:
        raise ChatError(f"custom provider {label} unreachable at {base}: {getattr(e, 'reason', e)}",
                        retryable=True) from None


def _chat(prompt, system, spec, timeout, max_tokens):
    m = resolve(current_spec() if spec is None else spec)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    if m.get("custom"):
        return _chat_custom(m, messages, max_tokens, timeout)
    body = {"model": m["spec"], "messages": messages, "temperature": 0, "max_tokens": max_tokens}
    url = f"http://{_gateway_addr()}/v1/chat/completions"
    try:
        data = _post_json(url, body, {"Content-Type": "application/json"}, timeout)
    except HTTPError as e:
        raise _http_chat_error(f"magpie gateway {m['spec']}", e) from None
    except URLError as e:
        if not _is_conn_refused(e):
            raise ChatError(f"magpie gateway unreachable at {_gateway_addr()}: {e}", retryable=True) from None
        return _chat_direct(m, messages, max_tokens, timeout)
    return _choice_text(data)


def chat(prompt, system="你是记忆整理助手，只输出合法 JSON。", spec=None, timeout=120, max_tokens=4096):
    """One non-streaming chat completion; returns the reply text.

    Failures raise ChatError (a RuntimeError) with .retryable / .status / .retry_after so
    callers can back off, degrade concurrency or trip a breaker.
    """
    try:
        return _chat(prompt, system, spec, timeout, max_tokens)
    except ChatError:
        raise
    except HTTPError as e:
        raise _http_chat_error("model", e) from None
    except URLError as e:
        raise ChatError(f"model request failed: {getattr(e, 'reason', e)}", retryable=True) from None
    except TimeoutError as e:
        raise ChatError(f"model request timed out: {e}", retryable=True) from None
    except ConnectionError as e:
        raise ChatError(f"model connection failed: {e}", retryable=True) from None
    except OSError as e:
        raise ChatError(f"model request failed: {e}", retryable=True) from None
    except ValueError as e:
        raise ChatError(f"model response invalid: {e}", retryable=True) from None
    except RuntimeError as e:
        raise ChatError(str(e), retryable=False) from e
