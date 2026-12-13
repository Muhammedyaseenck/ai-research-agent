
import hashlib
import hmac
import os
import secrets
import sys
import uuid
import traceback
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, Field


# Load environment variables from the project root.
PROJECT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_DIR / ".env")

sys.path.append(str(PROJECT_DIR))

from main import run_agent, ResearchResponse
from backend import database


FRONTEND_DIR = PROJECT_DIR / "frontend"

COOKIE_SECRET = os.getenv("VISITOR_COOKIE_SECRET")

if not COOKIE_SECRET:
    raise RuntimeError("VISITOR_COOKIE_SECRET is not configured.")

COOKIE_SECRET = COOKIE_SECRET.encode("utf-8")

VISITOR_LIMIT = 3
GLOBAL_LIMIT = 50
COOKIE_NAME = "ai_agent_visitor"

app = FastAPI(title="AI Research Agent API")

database.init_db()


# ---------- Request / response shapes ----------

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = None


class ChatResponse(BaseModel):
    conversation_id: str
    report: ResearchResponse


class ConversationSummary(BaseModel):
    id: str
    title: str
    created_at: str


class StoredMessage(BaseModel):
    role: str
    content: str
    report: ResearchResponse | None = None


class ConversationDetail(ConversationSummary):
    messages: list[StoredMessage]


# ---------- Visitor identity ----------

def sign_visitor_id(visitor_id: str) -> str:
    signature = hmac.new(
        COOKIE_SECRET,
        visitor_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    return f"{visitor_id}.{signature}"


def get_or_create_visitor(request: Request):
    """Validate the signed visitor cookie or create a new identity."""
    cookie_value = request.cookies.get(COOKIE_NAME)

    if cookie_value:
        try:
            visitor_id, signature = cookie_value.rsplit(".", 1)
            expected = sign_visitor_id(visitor_id).rsplit(".", 1)[1]

            if (
                visitor_id
                and hmac.compare_digest(signature, expected)
            ):
                return visitor_id, None

        except ValueError:
            pass

    visitor_id = secrets.token_urlsafe(32)

    return visitor_id, sign_visitor_id(visitor_id)


def visitor_database_id(visitor_id: str) -> str:
    """Avoid storing the raw visitor identifier in the database."""
    return hmac.new(
        COOKIE_SECRET,
        visitor_id.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


@app.middleware("http")
async def visitor_cookie_middleware(request: Request, call_next):
    visitor_id, new_cookie = get_or_create_visitor(request)

    request.state.visitor_id = visitor_database_id(visitor_id)

    response = await call_next(request)

    if new_cookie:
        response.set_cookie(
            key=COOKIE_NAME,
            value=new_cookie,
            max_age=60 * 60 * 24 * 365,
            httponly=True,
            secure=os.getenv("COOKIE_SECURE", "false").lower() == "true",
            samesite="lax",
            path="/",
        )

    return response


# ---------- Helpers ----------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_chat_history(messages: list[dict]):
    history = []

    for message in messages:
        if message["role"] == "user":
            history.append(
                HumanMessage(content=message["content"])
            )
        else:
            history.append(
                AIMessage(content=message["content"])
            )

    return history


def get_conversation_or_404(
    conv_id: str,
    owner_id: str,
) -> dict:
    conversation = database.get_conversation(
        conv_id,
        owner_id,
    )

    if conversation is None:
        raise HTTPException(
            status_code=404,
            detail="Conversation not found",
        )

    return conversation


def set_usage_headers(response: Response, remaining: int):
    response.headers["X-Questions-Remaining"] = str(remaining)


# ---------- Endpoints ----------

@app.get("/api/health")
def health_check():
    return {
        "status": "ok",
        "message": "Backend is running",
    }


@app.get("/api/usage")
def get_usage(request: Request):
    return database.get_daily_usage(
        request.state.visitor_id,
        VISITOR_LIMIT,
        GLOBAL_LIMIT,
    )


@app.post(
    "/api/conversations",
    response_model=ConversationSummary,
)
def create_conversation(request: Request):
    conv_id = str(uuid.uuid4())
    created_at = now_iso()
    owner_id = request.state.visitor_id

    with database.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO conversations
                (id, title, created_at, owner_id)
            VALUES (?, ?, ?, ?)
            """,
            (conv_id, "New chat", created_at, owner_id),
        )

    return ConversationSummary(
        id=conv_id,
        title="New chat",
        created_at=created_at,
    )


@app.get(
    "/api/conversations",
    response_model=list[ConversationSummary],
)
def list_conversations(request: Request):
    return database.list_conversations(
        request.state.visitor_id
    )


@app.get(
    "/api/conversations/{conv_id}",
    response_model=ConversationDetail,
)
def get_conversation(
    conv_id: str,
    request: Request,
):
    return get_conversation_or_404(
        conv_id,
        request.state.visitor_id,
    )


@app.delete("/api/conversations/{conv_id}")
def delete_conversation(
    conv_id: str,
    request: Request,
):
    deleted = database.delete_conversation(
        conv_id,
        request.state.visitor_id,
    )

    if not deleted:
        raise HTTPException(
            status_code=404,
            detail="Conversation not found",
        )

    return {"deleted": conv_id}


@app.post(
    "/api/chat",
    response_model=ChatResponse,
)
def chat(
    request: ChatRequest,
    http_request: Request,
    response: Response,
):
    owner_id = http_request.state.visitor_id

    # Verify conversation ownership before reserving usage.
    conv_id = request.conversation_id

    if conv_id is None:
        conv_id = str(uuid.uuid4())
        conversation = None
    else:
        conversation = get_conversation_or_404(
            conv_id,
            owner_id,
        )

    # Reserve usage before calling Gemini.
    usage = database.reserve_daily_usage(
        owner_id,
        VISITOR_LIMIT,
        GLOBAL_LIMIT,
    )

    if not usage["allowed"]:
        raise HTTPException(
            status_code=429,
            detail=(
                "Research is temporarily unavailable. "
                "Please try again tomorrow."
            ),
        )

    set_usage_headers(
        response,
        usage["remaining"],
    )

    history = (
        build_chat_history(conversation["messages"])
        if conversation
        else []
    )

    # Run the agent.
    try:
        report = run_agent(
            request.message,
            chat_history=history,
        )

    except Exception as e:
        print(f"Agent execution failed: {type(e).__name__}: {e}")
        traceback.print_exc()

        raise HTTPException(
            status_code=503,
            detail=(
                "Research is temporarily unavailable. "
                "Please try again tomorrow."
            ),
        )

    # Save the successful exchange.
    if conversation is None:
        title = request.message[:50]
        created_at = now_iso()
    else:
        title = conversation["title"]
        created_at = conversation["created_at"]

    if title == "New chat":
        title = request.message[:50]

    database.save_exchange(
        conv_id,
        owner_id,
        title,
        created_at,
        request.message,
        f"Topic: {report.topic}\n{report.summary}",
        report.model_dump(),
    )

    return ChatResponse(
        conversation_id=conv_id,
        report=report,
    )


# ---------- Frontend ----------

@app.get("/", include_in_schema=False)
def serve_index():
    return FileResponse(
        FRONTEND_DIR / "index.html"
    )


app.mount(
    "/static",
    StaticFiles(directory=FRONTEND_DIR),
    name="static",
)
