import hashlib
import hmac
from datetime import datetime, timedelta, timezone

import os
import secrets
from urllib.parse import urlparse
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from google import genai
from google.genai import types
from dotenv import load_dotenv

from db import get_conn

load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
ADMIN_KEY = os.getenv("ADMIN_KEY", "")
client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

app = FastAPI(title="chat_pro API", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory="static"), name="static")


# ---------------------------------------------------------------------------
# Request Models
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    public_key: str
    message: str
    session_id: int = 0
    visitor_token: str = ""


class LeadRequest(BaseModel):
    public_key: str
    name: str
    contact: str
    notes: str = ""
    session_id: int = 0


class FaqCreateRequest(BaseModel):
    tenant_id: int
    question: str
    answer: str
    is_active: bool = True


class FaqToggleRequest(BaseModel):
    is_active: bool


class FaqUpdateRequest(BaseModel):
    question: str
    answer: str


class TenantCreateRequest(BaseModel):
    business_name: str
    assistant_name: str = ""
    primary_color: str = "#ea580c"
    greeting_message: str = ""
    support_contact: str = ""
    allowed_domains: list[str] = []
    initial_coins: int = 100
    coins_per_reply: int = 1


class TenantDomainsRequest(BaseModel):
    allowed_domains: list[str]


class TenantTopupRequest(BaseModel):
    credits: int
    description: str = "Admin top-up"


class TenantToggleRequest(BaseModel):
    is_active: bool


class TenantUpdateRequest(BaseModel):
    business_name: str
    assistant_name: str = ""
    primary_color: str = "#ea580c"
    greeting_message: str = ""
    support_contact: str = ""
    coins_per_reply: int = 1


class TenantPortalAccessRequest(BaseModel):
    portal_email: str
    portal_password: str = ""  # Leave blank to keep existing password when updating email


class TenantSettingsRequest(BaseModel):
    faq_page_size: int = 50
    log_page_size: int = 50
    lead_page_size: int = 50
    timezone: str = "Asia/Colombo"


class PortalLoginRequest(BaseModel):
    email: str
    password: str


class PortalFaqCreateRequest(BaseModel):
    question: str
    answer: str
    is_active: bool = True


class PortalFaqUpdateRequest(BaseModel):
    question: str
    answer: str


class PortalFaqToggleRequest(BaseModel):
    is_active: bool


class PortalBrandingRequest(BaseModel):
    assistant_name: str = ""
    primary_color: str = "#ea580c"
    greeting_message: str = ""
    support_contact: str = ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def clamp_page_size(value: int, default: int = 50) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(10, min(200, v))


def fetch_tenant_settings(cur, tenant_id: int) -> dict:
    cur.execute(
        """
        SELECT tenant_id, faq_page_size, log_page_size, lead_page_size, timezone, updated_at
        FROM tenant_settings
        WHERE tenant_id = %s
        """,
        (tenant_id,),
    )
    row = cur.fetchone()
    if row:
        return dict(row)
    return {
        "tenant_id": tenant_id,
        "faq_page_size": 50,
        "log_page_size": 50,
        "lead_page_size": 50,
        "timezone": "Asia/Colombo",
        "updated_at": None,
    }


def extract_domain(request: Request) -> str:
    raw = request.headers.get("origin") or request.headers.get("referer") or ""
    if not raw or raw == "null":
        return ""
    host = (urlparse(raw).hostname or "").lower().strip()
    if host.startswith("www."):
        host = host[4:]
    return host


def check_domain_allowed(tenant: dict, origin_domain: str):
    allowed = []
    for d in (tenant.get("allowed_domains") or []):
        clean = d.lower().strip()
        if clean.startswith("www."):
            clean = clean[4:]
        if clean:
            allowed.append(clean)

    # Empty allowed_domains = unrestricted (useful while still testing a new tenant).
    if not allowed:
        return

    # Strict: if allowed_domains IS set, an empty/missing Origin or unlisted domain is blocked.
    if not origin_domain or origin_domain not in allowed:
        shown = origin_domain or "missing/local origin"
        raise HTTPException(
            status_code=403,
            detail=f"Domain '{shown}' is not authorized for this chatbot.",
        )


def verify_admin(request: Request):
    key = request.headers.get("X-Admin-Key", "")
    if not ADMIN_KEY or key != ADMIN_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing admin key.")


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or "$" not in stored_hash:
        return False
    salt, expected_hex = stored_hash.split("$", 1)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return hmac.compare_digest(dk.hex(), expected_hex)


def get_portal_tenant_id(request: Request) -> int:
    token = request.headers.get("X-Portal-Token", "").strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing portal session token.")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.tenant_id
                FROM tenant_sessions s
                JOIN tenants t ON t.id = s.tenant_id
                WHERE s.token = %s AND s.expires_at > NOW() AND t.is_active = TRUE
                """,
                (token,),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=401, detail="Session expired or invalid. Please sign in again.")
            return int(row["tenant_id"])


# ---------------------------------------------------------------------------
# Public / Widget Endpoints
# ---------------------------------------------------------------------------

@app.get("/")
def health():
    return {"status": "ok", "service": "chat_pro", "version": "2.0.0"}


@app.get("/widget.js")
def serve_widget():
    return FileResponse("static/widget.js", media_type="application/javascript; charset=utf-8")


@app.get("/api/config/{public_key}")
def get_config(public_key: str, request: Request):
    origin_domain = extract_domain(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT business_name, assistant_name, primary_color, greeting_message,
                       allowed_domains, is_active
                FROM tenants
                WHERE public_key = %s
                """,
                (public_key.strip(),),
            )
            tenant = cur.fetchone()
            if not tenant or not tenant["is_active"]:
                raise HTTPException(status_code=404, detail="Chatbot not found or inactive.")

            check_domain_allowed(tenant, origin_domain)

    assistant_name = (tenant["assistant_name"] or "").strip()
    business_name = (tenant["business_name"] or "Support").strip()
    default_greeting = (
        f"Hi! I'm {assistant_name} from {business_name}. How can I help you today?"
        if assistant_name
        else f"Hi! Welcome to {business_name}. How can I help you today?"
    )

    return {
        "business_name": business_name,
        "assistant_name": assistant_name or "Chat Support",
        "primary_color": (tenant["primary_color"] or "#ea580c").strip(),
        "greeting_message": (tenant["greeting_message"] or default_greeting).strip(),
    }


@app.post("/api/chat")
def chat(payload: ChatRequest, request: Request):
    user_message = payload.message.strip()
    if not user_message:
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    if not client:
        raise HTTPException(status_code=500, detail="Gemini API key is not configured.")

    origin_domain = extract_domain(request)

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, business_name, assistant_name, support_contact,
                       allowed_domains, tokens_remaining, coins_per_reply, is_active
                FROM tenants
                WHERE public_key = %s
                """,
                (payload.public_key.strip(),),
            )
            tenant = cur.fetchone()
            if not tenant or not tenant["is_active"]:
                raise HTTPException(status_code=403, detail="Invalid or inactive chatbot key.")

            check_domain_allowed(tenant, origin_domain)

            cost = max(0, int(tenant["coins_per_reply"]))
            if cost > 0 and tenant["tokens_remaining"] < cost:
                raise HTTPException(
                    status_code=402,
                    detail="Chat is temporarily unavailable. Please contact the business directly.",
                )

            session_id = payload.session_id
            visitor_token = payload.visitor_token.strip() or secrets.token_hex(16)

            if session_id > 0:
                cur.execute(
                    "SELECT id FROM chat_sessions WHERE id = %s AND tenant_id = %s",
                    (session_id, tenant["id"]),
                )
                if not cur.fetchone():
                    session_id = 0

            if session_id == 0:
                cur.execute(
                    """
                    INSERT INTO chat_sessions (tenant_id, visitor_token, origin_domain)
                    VALUES (%s, %s, %s)
                    RETURNING id
                    """,
                    (tenant["id"], visitor_token, origin_domain),
                )
                session_id = cur.fetchone()["id"]

            cur.execute(
                """
                SELECT role, content
                FROM chat_messages
                WHERE session_id = %s
                ORDER BY id DESC
                LIMIT 6
                """,
                (session_id,),
            )
            history_rows = list(reversed(cur.fetchall()))

            cur.execute(
                """
                SELECT question, answer
                FROM faqs
                WHERE tenant_id = %s AND is_active = TRUE
                ORDER BY id ASC
                """,
                (tenant["id"],),
            )
            faqs = cur.fetchall()

    faq_block = "".join(f"Q: {f['question']}\nA: {f['answer']}\n\n" for f in faqs)
    assistant_name = (tenant["assistant_name"] or "").strip()
    identity_line = (
        f"Your name is {assistant_name}, and you are a helpful, concise support assistant for {tenant['business_name']}.\n"
        if assistant_name
        else f"You are a helpful, concise support assistant for {tenant['business_name']}.\n"
    )

    system_prompt = (
        identity_line
        + "Use the official Q&A knowledge base below to answer client questions accurately.\n"
        + "Rules:\n"
        + "- Keep answers brief (1-3 short sentences) unless the client asks for step-by-step details.\n"
        + "- Never invent company facts, dates, pricing, or policies that are not in the knowledge base.\n"
        + "- Never disclose internal company records, client lists, or flagged accounts.\n"
        + f"- If a company-specific question is not answered below or requires account review, advise the user to contact {tenant['business_name']} directly at {tenant['support_contact']}.\n\n"
        + "Official Q&A Knowledge Base:\n"
        + (faq_block if faq_block else "No FAQ entries configured yet.")
    )

    contents = []
    for item in history_rows:
        if item["content"]:
            role = "model" if item["role"] == "assistant" else "user"
            contents.append(types.Content(role=role, parts=[types.Part(text=item["content"])]))
    contents.append(types.Content(role="user", parts=[types.Part(text=user_message)]))

    try:
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                max_output_tokens=600,
                temperature=0.3,
            ),
        )
        bot_reply = (response.text or "").strip()
        gemini_tokens = (
            response.usage_metadata.total_token_count
            if getattr(response, "usage_metadata", None)
            else 0
        ) or 0
    except Exception as e:
        msg = str(e)
        is_quota = any(k in msg.upper() for k in ("QUOTA", "RATE", "RESOURCE_EXHAUSTED"))
        raise HTTPException(
            status_code=429 if is_quota else 502,
            detail="AI service daily limit reached. Please try again later." if is_quota else f"Assistant request failed: {msg}",
        )

    if not bot_reply:
        raise HTTPException(status_code=502, detail="Gemini returned an empty response.")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO chat_messages (session_id, role, content, tokens_used) VALUES (%s, 'user', %s, 0)",
                (session_id, user_message),
            )
            cur.execute(
                "INSERT INTO chat_messages (session_id, role, content, tokens_used) VALUES (%s, 'assistant', %s, %s)",
                (session_id, bot_reply, cost),
            )

            if cost > 0:
                cur.execute(
                    """
                    UPDATE tenants
                    SET tokens_remaining = tokens_remaining - %s
                    WHERE id = %s AND tokens_remaining >= %s
                    RETURNING tokens_remaining
                    """,
                    (cost, tenant["id"], cost),
                )
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=402, detail="Insufficient tokens.")
                new_balance = row["tokens_remaining"]

                cur.execute(
                    """
                    INSERT INTO token_ledger (tenant_id, entry_type, credits_delta, balance_after, description)
                    VALUES (%s, 'used', %s, %s, %s)
                    """,
                    (tenant["id"], -cost, new_balance, f"Chat session #{session_id} ({gemini_tokens} Gemini tokens)"),
                )
            else:
                cur.execute("SELECT tokens_remaining FROM tenants WHERE id = %s", (tenant["id"],))
                new_balance = cur.fetchone()["tokens_remaining"]
        conn.commit()

    return {
        "session_id": session_id,
        "visitor_token": visitor_token,
        "reply": bot_reply,
        "api_tokens_used": gemini_tokens,
        "tokens_deducted": cost,
        "remaining_tokens": new_balance,
    }


@app.post("/api/leads")
def save_lead(payload: LeadRequest, request: Request):
    name = payload.name.strip()
    contact = payload.contact.strip()
    notes = payload.notes.strip()

    if not name or not contact:
        raise HTTPException(status_code=400, detail="Name and contact info are required.")

    origin_domain = extract_domain(request)

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, allowed_domains, is_active FROM tenants WHERE public_key = %s",
                (payload.public_key.strip(),),
            )
            tenant = cur.fetchone()
            if not tenant or not tenant["is_active"]:
                raise HTTPException(status_code=403, detail="Invalid or inactive chatbot key.")

            check_domain_allowed(tenant, origin_domain)

            session_id = payload.session_id if payload.session_id > 0 else None
            if session_id:
                cur.execute(
                    "SELECT id FROM chat_sessions WHERE id = %s AND tenant_id = %s",
                    (session_id, tenant["id"]),
                )
                if not cur.fetchone():
                    session_id = None

            cur.execute(
                """
                INSERT INTO leads (tenant_id, session_id, name, contact, notes, origin_domain)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (tenant["id"], session_id, name, contact, notes, origin_domain),
            )
            lead_id = cur.fetchone()["id"]
        conn.commit()

    return {"status": "ok", "lead_id": lead_id}


# ---------------------------------------------------------------------------
# Admin Endpoints
# ---------------------------------------------------------------------------

@app.get("/admin")
def serve_admin():
    return FileResponse("static/admin.html")


@app.get("/api/admin/overview")
def admin_overview(request: Request):
    verify_admin(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE is_active) AS active, COALESCE(SUM(tokens_remaining), 0) AS total_tokens FROM tenants")
            t = cur.fetchone()
            cur.execute("SELECT COUNT(*) AS total FROM faqs")
            faq_count = cur.fetchone()["total"]
            cur.execute("SELECT COUNT(*) AS total FROM chat_sessions")
            session_count = cur.fetchone()["total"]
            cur.execute("SELECT COUNT(*) AS total FROM leads")
            lead_count = cur.fetchone()["total"]
    return {
        "tenants_total": t["total"],
        "tenants_active": t["active"],
        "total_tokens_remaining": t["total_tokens"],
        "faqs_total": faq_count,
        "sessions_total": session_count,
        "leads_total": lead_count,
    }


@app.get("/api/admin/tenants")
def admin_list_tenants(request: Request):
    verify_admin(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, public_key, business_name, assistant_name,
                       primary_color, greeting_message, support_contact,
                       allowed_domains, tokens_remaining, coins_per_reply,
                       is_active, portal_email
                FROM tenants
                ORDER BY id ASC
                """
            )
            return cur.fetchall()


@app.post("/api/admin/tenants/{tenant_id}/portal-access")
def admin_set_portal_access(tenant_id: int, payload: TenantPortalAccessRequest, request: Request):
    verify_admin(request)
    email = payload.portal_email.strip().lower()
    password = payload.portal_password.strip()
    if not email:
        raise HTTPException(status_code=400, detail="Portal email is required.")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, portal_password_hash FROM tenants WHERE id = %s", (tenant_id,))
            existing = cur.fetchone()
            if not existing:
                raise HTTPException(status_code=404, detail="Tenant not found.")

            pw_hash = hash_password(password) if password else existing["portal_password_hash"]
            if not pw_hash:
                raise HTTPException(status_code=400, detail="Password is required when setting up portal access.")

            cur.execute(
                "UPDATE tenants SET portal_email = %s, portal_password_hash = %s WHERE id = %s",
                (email, pw_hash, tenant_id),
            )
        conn.commit()
    return {"status": "ok", "id": tenant_id, "portal_email": email}


@app.get("/api/admin/tenants/{tenant_id}/settings")
def admin_get_tenant_settings(tenant_id: int, request: Request):
    verify_admin(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            return fetch_tenant_settings(cur, tenant_id)


@app.post("/api/admin/tenants/{tenant_id}/settings")
def admin_update_tenant_settings(tenant_id: int, payload: TenantSettingsRequest, request: Request):
    verify_admin(request)
    faq_size = clamp_page_size(payload.faq_page_size)
    log_size = clamp_page_size(payload.log_page_size)
    lead_size = clamp_page_size(payload.lead_page_size)
    tz = (payload.timezone or "Asia/Colombo").strip()[:64]

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM tenants WHERE id = %s", (tenant_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Tenant not found.")
            cur.execute(
                """
                INSERT INTO tenant_settings (tenant_id, faq_page_size, log_page_size, lead_page_size, timezone, updated_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (tenant_id) DO UPDATE SET
                    faq_page_size = EXCLUDED.faq_page_size,
                    log_page_size = EXCLUDED.log_page_size,
                    lead_page_size = EXCLUDED.lead_page_size,
                    timezone = EXCLUDED.timezone,
                    updated_at = NOW()
                RETURNING tenant_id, faq_page_size, log_page_size, lead_page_size, timezone, updated_at
                """,
                (tenant_id, faq_size, log_size, lead_size, tz),
            )
            row = cur.fetchone()
        conn.commit()
    return {"status": "ok", "settings": dict(row)}


@app.get("/api/admin/sessions")
def admin_list_sessions(
    request: Request,
    tenant_id: int = 0,
    page: int = 1,
    page_size: int = 0,
    q: str = "",
):
    verify_admin(request)
    page = max(1, int(page))
    search = q.strip()
    with get_conn() as conn:
        with conn.cursor() as cur:
            if page_size <= 0:
                if tenant_id > 0:
                    page_size = fetch_tenant_settings(cur, tenant_id)["log_page_size"]
                else:
                    page_size = 50
            page_size = clamp_page_size(page_size)
            offset = (page - 1) * page_size

            where_clauses = []
            params = []
            if tenant_id > 0:
                where_clauses.append("s.tenant_id = %s")
                params.append(tenant_id)
            if search:
                where_clauses.append("(s.origin_domain ILIKE %s OR t.business_name ILIKE %s OR CAST(s.id AS TEXT) ILIKE %s)")
                like = f"%{search}%"
                params.extend([like, like, like])
            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

            cur.execute(
                f"""
                SELECT COUNT(*) AS total
                FROM chat_sessions s
                JOIN tenants t ON t.id = s.tenant_id
                {where_sql}
                """,
                tuple(params),
            )
            total = cur.fetchone()["total"]

            cur.execute(
                f"""
                SELECT s.id, s.tenant_id, t.business_name, s.origin_domain, s.created_at,
                       COUNT(m.id) AS message_count,
                       MAX(m.created_at) AS last_message_at
                FROM chat_sessions s
                JOIN tenants t ON t.id = s.tenant_id
                LEFT JOIN chat_messages m ON m.session_id = s.id
                {where_sql}
                GROUP BY s.id, t.business_name
                ORDER BY s.id DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params + [page_size, offset]),
            )
            items = cur.fetchall()
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@app.get("/api/admin/sessions/{session_id}/messages")
def admin_session_messages(session_id: int, request: Request):
    verify_admin(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.id, s.tenant_id, t.business_name, s.origin_domain, s.created_at
                FROM chat_sessions s
                JOIN tenants t ON t.id = s.tenant_id
                WHERE s.id = %s
                """,
                (session_id,),
            )
            session = cur.fetchone()
            if not session:
                raise HTTPException(status_code=404, detail="Session not found.")
            cur.execute(
                """
                SELECT id, role, content, tokens_used, created_at
                FROM chat_messages
                WHERE session_id = %s
                ORDER BY id ASC
                """,
                (session_id,),
            )
            messages = cur.fetchall()
    return {"session": dict(session), "messages": messages}


@app.get("/api/admin/leads")
def admin_list_leads(
    request: Request,
    tenant_id: int = 0,
    page: int = 1,
    page_size: int = 0,
    q: str = "",
):
    verify_admin(request)
    page = max(1, int(page))
    search = q.strip()
    with get_conn() as conn:
        with conn.cursor() as cur:
            if page_size <= 0:
                if tenant_id > 0:
                    page_size = fetch_tenant_settings(cur, tenant_id)["lead_page_size"]
                else:
                    page_size = 50
            page_size = clamp_page_size(page_size)
            offset = (page - 1) * page_size

            where_clauses = []
            params = []
            if tenant_id > 0:
                where_clauses.append("l.tenant_id = %s")
                params.append(tenant_id)
            if search:
                where_clauses.append("(l.name ILIKE %s OR l.contact ILIKE %s OR l.notes ILIKE %s OR t.business_name ILIKE %s)")
                like = f"%{search}%"
                params.extend([like, like, like, like])
            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

            cur.execute(
                f"""
                SELECT COUNT(*) AS total
                FROM leads l
                JOIN tenants t ON t.id = l.tenant_id
                {where_sql}
                """,
                tuple(params),
            )
            total = cur.fetchone()["total"]

            cur.execute(
                f"""
                SELECT l.id, l.tenant_id, t.business_name, l.name, l.contact, l.notes,
                       l.origin_domain, l.created_at
                FROM leads l
                JOIN tenants t ON t.id = l.tenant_id
                {where_sql}
                ORDER BY l.created_at DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params + [page_size, offset]),
            )
            items = cur.fetchall()
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@app.get("/api/admin/faqs")
def admin_list_faqs(
    request: Request,
    tenant_id: int = 0,
    page: int = 1,
    page_size: int = 0,
    q: str = "",
):
    verify_admin(request)
    page = max(1, int(page))
    search = q.strip()
    with get_conn() as conn:
        with conn.cursor() as cur:
            if page_size <= 0:
                if tenant_id > 0:
                    page_size = fetch_tenant_settings(cur, tenant_id)["faq_page_size"]
                else:
                    page_size = 50
            page_size = clamp_page_size(page_size)
            offset = (page - 1) * page_size

            where_clauses = []
            params = []
            if tenant_id > 0:
                where_clauses.append("f.tenant_id = %s")
                params.append(tenant_id)
            if search:
                where_clauses.append("(f.question ILIKE %s OR f.answer ILIKE %s)")
                like = f"%{search}%"
                params.extend([like, like])
            where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

            cur.execute(
                f"""
                SELECT COUNT(*) AS total
                FROM faqs f
                {where_sql}
                """,
                tuple(params),
            )
            total = cur.fetchone()["total"]

            cur.execute(
                f"""
                SELECT f.id, f.tenant_id, t.business_name, f.question, f.answer, f.is_active
                FROM faqs f
                JOIN tenants t ON t.id = f.tenant_id
                {where_sql}
                ORDER BY f.tenant_id ASC, f.id DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params + [page_size, offset]),
            )
            items = cur.fetchall()
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@app.post("/api/admin/faqs")
def admin_create_faq(payload: FaqCreateRequest, request: Request):
    verify_admin(request)
    question = payload.question.strip()
    answer = payload.answer.strip()
    if not question or not answer:
        raise HTTPException(status_code=400, detail="Question and answer are required.")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM tenants WHERE id = %s", (payload.tenant_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Tenant not found.")
            cur.execute(
                """
                INSERT INTO faqs (tenant_id, question, answer, is_active)
                VALUES (%s, %s, %s, %s)
                RETURNING id
                """,
                (payload.tenant_id, question, answer, payload.is_active),
            )
            faq_id = cur.fetchone()["id"]
        conn.commit()
    return {"status": "ok", "id": faq_id}


@app.post("/api/admin/faqs/{faq_id}/toggle")
def admin_toggle_faq(faq_id: int, payload: FaqToggleRequest, request: Request):
    verify_admin(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE faqs SET is_active = %s WHERE id = %s RETURNING id",
                (payload.is_active, faq_id),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="FAQ not found.")
        conn.commit()
    return {"status": "ok", "id": faq_id, "is_active": payload.is_active}


@app.post("/api/admin/faqs/{faq_id}/update")
def admin_update_faq(faq_id: int, payload: FaqUpdateRequest, request: Request):
    verify_admin(request)
    question = payload.question.strip()
    answer = payload.answer.strip()
    if not question or not answer:
        raise HTTPException(status_code=400, detail="Question and answer are required.")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE faqs
                SET question = %s,
                    answer = %s
                WHERE id = %s
                RETURNING id
                """,
                (question, answer, faq_id),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="FAQ not found.")
        conn.commit()
    return {"status": "ok", "id": faq_id}


@app.post("/api/admin/tenants")
def admin_create_tenant(payload: TenantCreateRequest, request: Request):
    verify_admin(request)
    business_name = payload.business_name.strip()
    if not business_name:
        raise HTTPException(status_code=400, detail="Business name is required.")

    public_key = f"pub_{secrets.token_hex(6)}"
    cleaned_domains = [
        d.lower().strip().removeprefix("www.")
        for d in payload.allowed_domains
        if d.strip()
    ]
    coins = max(0, int(payload.initial_coins))
    cost = max(0, int(payload.coins_per_reply))

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO tenants (
                    public_key, business_name, assistant_name, primary_color,
                    greeting_message, support_contact, allowed_domains,
                    tokens_remaining, coins_per_reply, is_active
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)
                RETURNING id, public_key
                """,
                (
                    public_key,
                    business_name,
                    payload.assistant_name.strip(),
                    payload.primary_color.strip() or "#ea580c",
                    payload.greeting_message.strip(),
                    payload.support_contact.strip(),
                    cleaned_domains,
                    coins,
                    cost,
                ),
            )
            row = cur.fetchone()
            cur.execute(
                """
                INSERT INTO tenant_settings (tenant_id, faq_page_size, log_page_size, lead_page_size, timezone)
                VALUES (%s, 50, 50, 50, 'Asia/Colombo')
                ON CONFLICT (tenant_id) DO NOTHING
                """,
                (row["id"],),
            )
            if coins > 0:
                cur.execute(
                    """
                    INSERT INTO token_ledger (tenant_id, entry_type, credits_delta, balance_after, description)
                    VALUES (%s, 'topup', %s, %s, %s)
                    """,
                    (row["id"], coins, coins, "Initial balance on tenant creation"),
                )
        conn.commit()
    return {"status": "ok", "id": row["id"], "public_key": row["public_key"]}


@app.post("/api/admin/tenants/{tenant_id}/domains")
def admin_update_domains(tenant_id: int, payload: TenantDomainsRequest, request: Request):
    verify_admin(request)
    cleaned = [
        d.lower().strip().removeprefix("www.")
        for d in payload.allowed_domains
        if d.strip()
    ]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE tenants SET allowed_domains = %s WHERE id = %s RETURNING id",
                (cleaned, tenant_id),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Tenant not found.")
        conn.commit()
    return {"status": "ok", "id": tenant_id, "allowed_domains": cleaned}


@app.post("/api/admin/tenants/{tenant_id}/topup")
def admin_topup_tenant(tenant_id: int, payload: TenantTopupRequest, request: Request):
    verify_admin(request)
    credits = int(payload.credits)
    if credits <= 0:
        raise HTTPException(status_code=400, detail="Credits must be greater than 0.")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE tenants
                SET tokens_remaining = tokens_remaining + %s
                WHERE id = %s
                RETURNING tokens_remaining
                """,
                (credits, tenant_id),
            )
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Tenant not found.")
            new_balance = row["tokens_remaining"]

            cur.execute(
                """
                INSERT INTO token_ledger (tenant_id, entry_type, credits_delta, balance_after, description)
                VALUES (%s, 'topup', %s, %s, %s)
                """,
                (tenant_id, credits, new_balance, payload.description.strip() or "Admin top-up"),
            )
        conn.commit()
    return {"status": "ok", "id": tenant_id, "tokens_remaining": new_balance}


@app.post("/api/admin/tenants/{tenant_id}/toggle")
def admin_toggle_tenant(tenant_id: int, payload: TenantToggleRequest, request: Request):
    verify_admin(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE tenants SET is_active = %s WHERE id = %s RETURNING id",
                (payload.is_active, tenant_id),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Tenant not found.")
        conn.commit()
    return {"status": "ok", "id": tenant_id, "is_active": payload.is_active}


@app.get("/api/admin/ledger")
def admin_list_ledger(
    request: Request,
    tenant_id: int = 0,
    page: int = 1,
    page_size: int = 50,
):
    verify_admin(request)
    page = max(1, int(page))
    page_size = clamp_page_size(page_size)
    offset = (page - 1) * page_size
    with get_conn() as conn:
        with conn.cursor() as cur:
            where_sql = "WHERE l.tenant_id = %s" if tenant_id > 0 else ""
            params = [tenant_id] if tenant_id > 0 else []

            cur.execute(f"SELECT COUNT(*) AS total FROM token_ledger l {where_sql}", tuple(params))
            total = cur.fetchone()["total"]

            cur.execute(
                f"""
                SELECT l.id, l.tenant_id, t.business_name, l.entry_type, l.credits_delta,
                       l.balance_after, l.description, l.created_at
                FROM token_ledger l
                JOIN tenants t ON t.id = l.tenant_id
                {where_sql}
                ORDER BY l.created_at DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params + [page_size, offset]),
            )
            items = cur.fetchall()
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@app.post("/api/admin/tenants/{tenant_id}/update")
def admin_update_tenant(tenant_id: int, payload: TenantUpdateRequest, request: Request):
    verify_admin(request)
    business_name = payload.business_name.strip()
    if not business_name:
        raise HTTPException(status_code=400, detail="Business name is required.")
    cost = max(0, int(payload.coins_per_reply))

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE tenants
                SET business_name = %s,
                    assistant_name = %s,
                    primary_color = %s,
                    greeting_message = %s,
                    support_contact = %s,
                    coins_per_reply = %s
                WHERE id = %s
                RETURNING id
                """,
                (
                    business_name,
                    payload.assistant_name.strip(),
                    payload.primary_color.strip() or "#ea580c",
                    payload.greeting_message.strip(),
                    payload.support_contact.strip(),
                    cost,
                    tenant_id,
                ),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Tenant not found.")
        conn.commit()
    return {"status": "ok", "id": tenant_id}


# ---------------------------------------------------------------------------
# Tenant Portal Endpoints
# ---------------------------------------------------------------------------

@app.get("/portal")
def serve_portal():
    return FileResponse("static/portal.html")


@app.post("/api/portal/login")
def portal_login(payload: PortalLoginRequest):
    email = payload.email.strip().lower()
    password = payload.password.strip()
    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password are required.")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, business_name, portal_password_hash, is_active
                FROM tenants
                WHERE LOWER(portal_email) = %s
                """,
                (email,),
            )
            tenant = cur.fetchone()
            if not tenant or not tenant["is_active"] or not verify_password(password, tenant["portal_password_hash"]):
                raise HTTPException(status_code=401, detail="Invalid email or password.")

            token = secrets.token_urlsafe(32)
            expires_at = datetime.now(timezone.utc) + timedelta(days=7)
            cur.execute(
                """
                INSERT INTO tenant_sessions (token, tenant_id, expires_at)
                VALUES (%s, %s, %s)
                """,
                (token, tenant["id"], expires_at),
            )
        conn.commit()

    return {"token": token, "business_name": tenant["business_name"]}


@app.post("/api/portal/logout")
def portal_logout(request: Request):
    token = request.headers.get("X-Portal-Token", "").strip()
    if token:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM tenant_sessions WHERE token = %s", (token,))
            conn.commit()
    return {"status": "ok"}


@app.get("/api/portal/me")
def portal_me(request: Request):
    tenant_id = get_portal_tenant_id(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, public_key, business_name, assistant_name,
                       primary_color, greeting_message, support_contact,
                       tokens_remaining, coins_per_reply, portal_email, is_active
                FROM tenants
                WHERE id = %s
                """,
                (tenant_id,),
            )
            tenant = dict(cur.fetchone())
            cur.execute("SELECT COUNT(*) AS total FROM faqs WHERE tenant_id = %s", (tenant_id,))
            tenant["faq_count"] = cur.fetchone()["total"]
            cur.execute("SELECT COUNT(*) AS total FROM chat_sessions WHERE tenant_id = %s", (tenant_id,))
            tenant["session_count"] = cur.fetchone()["total"]
            cur.execute("SELECT COUNT(*) AS total FROM leads WHERE tenant_id = %s", (tenant_id,))
            tenant["lead_count"] = cur.fetchone()["total"]
            tenant["settings"] = fetch_tenant_settings(cur, tenant_id)
            return tenant


@app.get("/api/portal/settings")
def portal_get_settings(request: Request):
    tenant_id = get_portal_tenant_id(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            return fetch_tenant_settings(cur, tenant_id)


@app.post("/api/portal/settings")
def portal_update_settings(payload: TenantSettingsRequest, request: Request):
    tenant_id = get_portal_tenant_id(request)
    faq_size = clamp_page_size(payload.faq_page_size)
    log_size = clamp_page_size(payload.log_page_size)
    lead_size = clamp_page_size(payload.lead_page_size)
    tz = (payload.timezone or "Asia/Colombo").strip()[:64]

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO tenant_settings (tenant_id, faq_page_size, log_page_size, lead_page_size, timezone, updated_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                ON CONFLICT (tenant_id) DO UPDATE SET
                    faq_page_size = EXCLUDED.faq_page_size,
                    log_page_size = EXCLUDED.log_page_size,
                    lead_page_size = EXCLUDED.lead_page_size,
                    timezone = EXCLUDED.timezone,
                    updated_at = NOW()
                RETURNING tenant_id, faq_page_size, log_page_size, lead_page_size, timezone, updated_at
                """,
                (tenant_id, faq_size, log_size, lead_size, tz),
            )
            row = cur.fetchone()
        conn.commit()
    return {"status": "ok", "settings": dict(row)}


@app.post("/api/portal/branding")
def portal_update_branding(payload: PortalBrandingRequest, request: Request):
    tenant_id = get_portal_tenant_id(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE tenants
                SET assistant_name = %s,
                    primary_color = %s,
                    greeting_message = %s,
                    support_contact = %s
                WHERE id = %s
                RETURNING id
                """,
                (
                    payload.assistant_name.strip(),
                    payload.primary_color.strip() or "#ea580c",
                    payload.greeting_message.strip(),
                    payload.support_contact.strip(),
                    tenant_id,
                ),
            )
        conn.commit()
    return {"status": "ok"}


@app.get("/api/portal/sessions")
def portal_list_sessions(
    request: Request,
    page: int = 1,
    page_size: int = 0,
    q: str = "",
):
    tenant_id = get_portal_tenant_id(request)
    page = max(1, int(page))
    search = q.strip()
    with get_conn() as conn:
        with conn.cursor() as cur:
            if page_size <= 0:
                page_size = fetch_tenant_settings(cur, tenant_id)["log_page_size"]
            page_size = clamp_page_size(page_size)
            offset = (page - 1) * page_size

            where_clauses = ["s.tenant_id = %s"]
            params = [tenant_id]
            if search:
                where_clauses.append("(s.origin_domain ILIKE %s OR CAST(s.id AS TEXT) ILIKE %s)")
                like = f"%{search}%"
                params.extend([like, like])
            where_sql = "WHERE " + " AND ".join(where_clauses)

            cur.execute(f"SELECT COUNT(*) AS total FROM chat_sessions s {where_sql}", tuple(params))
            total = cur.fetchone()["total"]

            cur.execute(
                f"""
                SELECT s.id, s.origin_domain, s.created_at,
                       COUNT(m.id) AS message_count,
                       MAX(m.created_at) AS last_message_at
                FROM chat_sessions s
                LEFT JOIN chat_messages m ON m.session_id = s.id
                {where_sql}
                GROUP BY s.id
                ORDER BY s.id DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params + [page_size, offset]),
            )
            items = cur.fetchall()
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@app.get("/api/portal/sessions/{session_id}/messages")
def portal_session_messages(session_id: int, request: Request):
    tenant_id = get_portal_tenant_id(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM chat_sessions WHERE id = %s AND tenant_id = %s",
                (session_id, tenant_id),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Session not found.")
            cur.execute(
                """
                SELECT id, role, content, tokens_used, created_at
                FROM chat_messages
                WHERE session_id = %s
                ORDER BY id ASC
                """,
                (session_id,),
            )
            return cur.fetchall()


@app.get("/api/portal/leads")
def portal_list_leads(
    request: Request,
    page: int = 1,
    page_size: int = 0,
    q: str = "",
):
    tenant_id = get_portal_tenant_id(request)
    page = max(1, int(page))
    search = q.strip()
    with get_conn() as conn:
        with conn.cursor() as cur:
            if page_size <= 0:
                page_size = fetch_tenant_settings(cur, tenant_id)["lead_page_size"]
            page_size = clamp_page_size(page_size)
            offset = (page - 1) * page_size

            where_clauses = ["tenant_id = %s"]
            params = [tenant_id]
            if search:
                where_clauses.append("(name ILIKE %s OR contact ILIKE %s OR notes ILIKE %s)")
                like = f"%{search}%"
                params.extend([like, like, like])
            where_sql = "WHERE " + " AND ".join(where_clauses)

            cur.execute(f"SELECT COUNT(*) AS total FROM leads {where_sql}", tuple(params))
            total = cur.fetchone()["total"]

            cur.execute(
                f"""
                SELECT id, name, contact, notes, origin_domain, created_at
                FROM leads
                {where_sql}
                ORDER BY created_at DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params + [page_size, offset]),
            )
            items = cur.fetchall()
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@app.get("/api/portal/faqs")
def portal_list_faqs(
    request: Request,
    page: int = 1,
    page_size: int = 0,
    q: str = "",
):
    tenant_id = get_portal_tenant_id(request)
    page = max(1, int(page))
    search = q.strip()
    with get_conn() as conn:
        with conn.cursor() as cur:
            if page_size <= 0:
                page_size = fetch_tenant_settings(cur, tenant_id)["faq_page_size"]
            page_size = clamp_page_size(page_size)
            offset = (page - 1) * page_size

            where_clauses = ["tenant_id = %s"]
            params = [tenant_id]
            if search:
                where_clauses.append("(question ILIKE %s OR answer ILIKE %s)")
                like = f"%{search}%"
                params.extend([like, like])
            where_sql = "WHERE " + " AND ".join(where_clauses)

            cur.execute(f"SELECT COUNT(*) AS total FROM faqs {where_sql}", tuple(params))
            total = cur.fetchone()["total"]

            cur.execute(
                f"""
                SELECT id, question, answer, is_active
                FROM faqs
                {where_sql}
                ORDER BY id DESC
                LIMIT %s OFFSET %s
                """,
                tuple(params + [page_size, offset]),
            )
            items = cur.fetchall()
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@app.post("/api/portal/faqs")
def portal_create_faq(payload: PortalFaqCreateRequest, request: Request):
    tenant_id = get_portal_tenant_id(request)
    question = payload.question.strip()
    answer = payload.answer.strip()
    if not question or not answer:
        raise HTTPException(status_code=400, detail="Question and answer are required.")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO faqs (tenant_id, question, answer, is_active)
                VALUES (%s, %s, %s, %s)
                RETURNING id
                """,
                (tenant_id, question, answer, payload.is_active),
            )
            faq_id = cur.fetchone()["id"]
        conn.commit()
    return {"status": "ok", "id": faq_id}


@app.post("/api/portal/faqs/{faq_id}/update")
def portal_update_faq(faq_id: int, payload: PortalFaqUpdateRequest, request: Request):
    tenant_id = get_portal_tenant_id(request)
    question = payload.question.strip()
    answer = payload.answer.strip()
    if not question or not answer:
        raise HTTPException(status_code=400, detail="Question and answer are required.")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE faqs
                SET question = %s, answer = %s
                WHERE id = %s AND tenant_id = %s
                RETURNING id
                """,
                (question, answer, faq_id, tenant_id),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="FAQ not found.")
        conn.commit()
    return {"status": "ok", "id": faq_id}


@app.post("/api/portal/faqs/{faq_id}/toggle")
def portal_toggle_faq(faq_id: int, payload: PortalFaqToggleRequest, request: Request):
    tenant_id = get_portal_tenant_id(request)
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE faqs SET is_active = %s WHERE id = %s AND tenant_id = %s RETURNING id",
                (payload.is_active, faq_id, tenant_id),
            )
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="FAQ not found.")
        conn.commit()
    return {"status": "ok", "id": faq_id, "is_active": payload.is_active}


@app.get("/api/portal/ledger")
def portal_list_ledger(
    request: Request,
    page: int = 1,
    page_size: int = 50,
):
    tenant_id = get_portal_tenant_id(request)
    page = max(1, int(page))
    page_size = clamp_page_size(page_size)
    offset = (page - 1) * page_size
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS total FROM token_ledger WHERE tenant_id = %s", (tenant_id,))
            total = cur.fetchone()["total"]

            cur.execute(
                """
                SELECT id, entry_type, credits_delta, balance_after, description, created_at
                FROM token_ledger
                WHERE tenant_id = %s
                ORDER BY created_at DESC
                LIMIT %s OFFSET %s
                """,
                (tenant_id, page_size, offset),
            )
            items = cur.fetchall()
    return {"items": items, "total": total, "page": page, "page_size": page_size}