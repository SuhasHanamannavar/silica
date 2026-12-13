"""
Shared Upstash Redis Authentication & Security Module for Silica.
Matches Checkmate's scrypt password hashing, HMAC-SHA-256 session tokens,
and DynamoDB-compatible Upstash Redis Hash storage (zero AWS keys).
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

AUTH_HASH = "cm:table:silica-users"
DATA_HASH = "cm:table:kin-data"
LOCAL_AUTH_FILE = os.path.join(tempfile.gettempdir(), "silica-sovereign-users.json")
CHECKMATE_AUTH_ORIGIN = os.environ.get("CHECKMATE_AUTH_ORIGIN", "https://checkmateee-self.vercel.app")


def _delegate_to_checkmate_auth(payload: dict):
    endpoint = CHECKMATE_AUTH_ORIGIN.rstrip("/") + "/api/auth"
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok"):
                return {
                    "token": data.get("token"),
                    "apiKey": data.get("apiKey"),
                    "user": data.get("user"),
                    "source": data.get("source") or "Upstash Redis",
                }, None
            return None, data.get("error") or "Authentication failed"
    except urllib.error.HTTPError as he:
        try:
            err_body = json.loads(he.read().decode("utf-8"))
            return None, err_body.get("error") or f"HTTP {he.code}"
        except Exception:
            return None, f"Authentication failed (HTTP {he.code})"
    except Exception:
        return None, None


def _load_local_users():
    try:
        if os.path.isfile(LOCAL_AUTH_FILE):
            with open(LOCAL_AUTH_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def _save_local_users(users: dict):
    try:
        with open(LOCAL_AUTH_FILE, "w", encoding="utf-8") as f:
            json.dump(users, f)
    except Exception:
        pass


def _load_local_env():
    if os.environ.get("UPSTASH_REDIS_REST_URL") or os.environ.get("KV_REST_API_URL"):
        return
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if os.path.isfile(env_path):
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k and k not in os.environ:
                        os.environ[k] = v
        except Exception:
            pass


_load_local_env()


def _upstash_creds():
    url = (os.environ.get("UPSTASH_REDIS_REST_URL") or os.environ.get("KV_REST_API_URL") or "").rstrip("/")
    tok = os.environ.get("UPSTASH_REDIS_REST_TOKEN") or os.environ.get("KV_REST_API_TOKEN") or ""
    return url, tok


def _redis_cmd(cmd_list):
    url, tok = _upstash_creds()
    if not url or not tok:
        return None
    req = urllib.request.Request(
        url,
        data=json.dumps(cmd_list).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {tok}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        if data.get("error"):
            raise RuntimeError(data["error"])
        return data.get("result")


def _get_auth_secret():
    if os.environ.get("AUTH_SECRET"):
        return os.environ["AUTH_SECRET"]
    _, tok = _upstash_creds()
    seed = tok or "checkmate-local-dev-secret"
    return hashlib.sha256(("cm-auth:" + seed).encode("utf-8")).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt.encode("utf-8"),
        n=16384,
        r=8,
        p=1,
        dklen=32,
    ).hex()
    return f"scrypt${salt}${derived}"


def verify_password(password: str, stored: str) -> bool:
    if not stored or not password:
        return False
    if stored.startswith("scrypt$"):
        parts = stored.split("$")
        if len(parts) != 3:
            return False
        salt, expected_hex = parts[1], parts[2]
        try:
            actual = hashlib.scrypt(
                password.encode("utf-8"),
                salt=salt.encode("utf-8"),
                n=16384,
                r=8,
                p=1,
                dklen=32,
            )
            expected = bytes.fromhex(expected_hex)
            return len(actual) == len(expected) and hmac.compare_digest(actual, expected)
        except Exception:
            return False
    return hmac.compare_digest(password.encode("utf-8"), stored.encode("utf-8"))


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(b64u: str) -> bytes:
    pad = "=" * ((4 - len(b64u) % 4) % 4)
    return base64.urlsafe_b64decode((b64u + pad).encode("ascii"))


def sign_token(payload: dict) -> str:
    data = {
        "email": payload.get("email", ""),
        "tenantId": payload.get("tenantId", ""),
        "role": payload.get("role", "engineer"),
        "name": payload.get("name", ""),
        "company": payload.get("company", ""),
        "iat": int(time.time() * 1000),
    }
    body = _b64url_encode(json.dumps(data, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(
        _get_auth_secret().encode("utf-8"),
        body.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{body}.{sig}"


def verify_token(token: str):
    if not token or "." not in token:
        return None
    body, sig = token.split(".", 1)
    expected = hmac.new(
        _get_auth_secret().encode("utf-8"),
        body.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        parsed = json.loads(_b64url_decode(body).decode("utf-8"))
        return parsed if parsed and parsed.get("email") else None
    except Exception:
        return None


def _ensure_tenant_api_key(tenant_id: str, company: str):
    try:
        vals = _redis_cmd(["HVALS", DATA_HASH]) or []
        for raw in vals:
            try:
                it = json.loads(raw)
                if it.get("PK", {}).get("S", "").startswith("CHECKMATE#KEYS") and it.get("tenantId", {}).get("S") == tenant_id:
                    return it.get("key", {}).get("S")
            except Exception:
                pass
        key_id = secrets.token_hex(4)
        api_key = "cm_live_" + secrets.token_hex(16)
        item = {
            "PK": {"S": "CHECKMATE#KEYS"},
            "SK": {"S": f"KEY#{key_id}"},
            "name": {"S": f"{company or 'Company'} Production API Key"},
            "key": {"S": api_key},
            "prefix": {"S": api_key[:10] + "..."},
            "status": {"S": "ACTIVE"},
            "tenantId": {"S": tenant_id},
            "company": {"S": company or "Company Workspace"},
            "scopes": {"S": json.dumps(["read", "protected_read", "workspace_activation"])},
            "created_at": {"S": datetime.now(timezone.utc).isoformat()},
        }
        _redis_cmd(["HSET", DATA_HASH, f"CHECKMATE#KEYS::KEY#{key_id}", json.dumps(item)])
        return api_key
    except Exception:
        return None


def auth_signup(name: str, email: str, password: str, company: str = ""):
    email = (email or "").strip().lower()
    password = (password or "").strip()
    name = (name or "").strip() or (email.split("@")[0] if "@" in email else "Engineer")
    company = (company or "").strip() or f"{name} Workspace"

    if not email or not password or len(password) < 4:
        return None, "Email and password (min 4 characters) are required"

    slug = re.sub(r"[^a-z0-9]+", "-", company.lower()).strip("-")
    tenant_id = slug or f"tenant-{secrets.token_hex(3)}"

    url, tok = _upstash_creds()
    pw_hash = hash_password(password)
    item = {
        "email": {"S": email},
        "password": {"S": pw_hash},
        "name": {"S": name},
        "company": {"S": company},
        "tenantId": {"S": tenant_id},
        "role": {"S": "admin"},
        "created_at": {"N": str(int(time.time() * 1000))},
    }

    api_key = None
    if url and tok:
        existing_raw = _redis_cmd(["HGET", AUTH_HASH, f"EMAIL::{email}"])
        if existing_raw:
            return None, "An account with this email already exists. Please sign in."
        _redis_cmd(["HSET", AUTH_HASH, f"EMAIL::{email}", json.dumps(item)])
        api_key = _ensure_tenant_api_key(tenant_id, company)
    else:
        delegated, derr = _delegate_to_checkmate_auth({
            "action": "register",
            "email": email,
            "password": password,
            "name": name,
            "company": company,
        })
        if delegated or derr:
            return delegated, derr
        local_users = _load_local_users()
        if email in local_users:
            return None, "An account with this email already exists. Please sign in."
        local_users[email] = item
        _save_local_users(local_users)

    user = {
        "email": email,
        "name": name,
        "company": company,
        "tenantId": tenant_id,
        "role": "admin",
    }
    token = sign_token(user)
    return {"token": token, "apiKey": api_key, "user": user, "source": "Upstash Redis" if (url and tok) else "Sovereign Local Store"}, None


def auth_login(email: str, password: str):
    email = (email or "").strip().lower()
    password = (password or "").strip()
    if not email or not password:
        return None, "Email and password are required"

    url, tok = _upstash_creds()
    item = None
    if url and tok:
        raw = _redis_cmd(["HGET", AUTH_HASH, f"EMAIL::{email}"])
        if not raw:
            return None, "Account not found. Switch to Create Account to register."
        item = json.loads(raw)
    else:
        delegated, derr = _delegate_to_checkmate_auth({
            "action": "login",
            "email": email,
            "password": password,
        })
        if delegated or derr:
            return delegated, derr
        local_users = _load_local_users()
        item = local_users.get(email)
        if not item:
            return None, "Account not found. Switch to Create Account to register."

    stored_pw = item.get("password", {}).get("S", "")
    if not verify_password(password, stored_pw):
        return None, "Incorrect password for this account."

    name = item.get("name", {}).get("S", email.split("@")[0])
    company = item.get("company", {}).get("S", f"{name} Workspace")
    tenant_id = item.get("tenantId", {}).get("S") or re.sub(r"[^a-z0-9]+", "-", email.split("@")[0].lower()).strip("-")
    role = item.get("role", {}).get("S", "admin")

    api_key = None
    if url and tok:
        if not stored_pw.startswith("scrypt$"):
            item["password"] = {"S": hash_password(password)}
            item["company"] = {"S": company}
            item["tenantId"] = {"S": tenant_id}
            try:
                _redis_cmd(["HSET", AUTH_HASH, f"EMAIL::{email}", json.dumps(item)])
            except Exception:
                pass
        api_key = _ensure_tenant_api_key(tenant_id, company)

    user = {"email": email, "name": name, "company": company, "tenantId": tenant_id, "role": role}
    return {"token": sign_token(user), "apiKey": api_key, "user": user, "source": "Upstash Redis" if (url and tok) else "Sovereign Local Store"}, None
