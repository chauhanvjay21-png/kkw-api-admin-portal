import os, io, re, hashlib, time
from typing import Optional
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
from dotenv import load_dotenv
import httpx

load_dotenv()

app = FastAPI(title="KKW Direct Upload API", version="1.0")
limiter = Limiter(key_func=get_remote_address)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins if origins != ["*"] else ["*"],
    allow_credentials=True,
    allow_methods=["POST", "OPTIONS"],
    allow_headers=["*"],
)

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
FOLDER_ID = os.getenv("DRIVE_FOLDER_ID")
MAX_BYTES = int(os.getenv("MAX_FILE_MB", "25")) * 1024 * 1024
APPS_SCRIPT_URL = os.getenv("APPS_SCRIPT_URL", "").rstrip("/")
SHARED_SECRET = os.getenv("SHARED_SECRET", "")

def get_drive_service():
    creds = service_account.Credentials.from_service_account_file(
        os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "service-account.json"),
        scopes=SCOPES,
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)

async def verify_token(token: str) -> dict:
    """Re-use existing Apps Script session validation."""
    if not token:
        raise HTTPException(401, "Missing session token")
    if not APPS_SCRIPT_URL:
        # Dev fallback – replace with real check in production
        return {"user_id": "dev", "role": "admin"}
    async with httpx.AsyncClient(timeout=12) as client:
        # Lightweight “whoami” – you can add a new action in code.gs if you prefer
        r = await client.post(APPS_SCRIPT_URL, json={"action": "getPapers", "token": token})
        if r.status_code != 200:
            raise HTTPException(401, "Invalid or expired session")
        data = r.json()
        if data.get("error"):
            raise HTTPException(401, data["error"])
        return {"ok": True}

def clean_filename(name: str) -> str:
    name = os.path.basename(name)
    name = re.sub(r"[^\w.\-() ]+", "_", name)
    return name[:180] or "document.pdf"

@app.post("/upload")
@limiter.limit("12/minute")
async def upload_pdf(
    request: Request,
    file: UploadFile = File(...),
    token: str = Form(...),
    notes: Optional[str] = Form(""),
):
    await verify_token(token)

    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF files are allowed")

    content = await file.read()
    if len(content) == 0:
        raise HTTPException(400, "Empty file")
    if len(content) > MAX_BYTES:
        raise HTTPException(400, f"File too large (max {MAX_BYTES // (1024*1024)} MB)")

    # Basic PDF magic-byte check
    if not content.startswith(b"%PDF"):
        raise HTTPException(400, "File does not look like a valid PDF")

    safe_name = clean_filename(file.filename)
    service = get_drive_service()

    media = MediaIoBaseUpload(io.BytesIO(content), mimetype="application/pdf", resumable=True)
    meta = {
        "name": safe_name,
        "parents": [FOLDER_ID] if FOLDER_ID else [],
        "description": f"KKW Staff Portal upload | {notes or ''}"[:900],
    }
    created = service.files().create(
        body=meta,
        media_body=media,
        fields="id,name,webViewLink,webContentLink",
        supportsAllDrives=True,
    ).execute()

    file_id = created["id"]

    # Anyone with the link can view (same behaviour staff already expect)
    service.permissions().create(
        fileId=file_id,
        body={"type": "anyone", "role": "reader"},
        supportsAllDrives=True,
    ).execute()

    # Prefer the classic view link the portal already understands
    view_url = f"https://drive.google.com/file/d/{file_id}/view"

    return {
        "success": True,
        "pdf_url": view_url,
        "file_name": created.get("name") or safe_name,
        "file_id": file_id,
        "size": len(content),
    }

@app.get("/health")
def health():
    return {"status": "ok", "service": "kkw-upload"}
