import os
import uuid
import zipfile
import tempfile
import subprocess
from pathlib import Path

import httpx
import pymysql
from fastapi import FastAPI, UploadFile, File, HTTPException, Request
from pydantic import BaseModel

# --- إعدادات البوت ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "")

# --- إعدادات TiDB Cloud ---
DB_HOST = os.getenv("DB_HOST", "gateway01.ap-northeast-1.prod.aws.tidbcloud.com")
DB_PORT = int(os.getenv("DB_PORT", "4000"))
DB_USER = os.getenv("DB_USER", "44Bi191NLSbz1SZ.root")
DB_PASS = os.getenv("DB_PASS", "EWapI8Bppxse30KX")
DB_NAME = os.getenv("DB_NAME", "tg_runner")  # قاعدة بيانات مستقلة بدل sys المحمية

TMP_PROJECTS = Path("/tmp/hosted_projects")
TMP_PROJECTS.mkdir(parents=True, exist_ok=True)

MAX_ZIP_SIZE = 4 * 1024 * 1024  # 4MB (مناسب لحدود Vercel Serverless)
MAX_FILES = 100

app = FastAPI(title="TG Zip Runner - Vercel + TiDB")


def get_db(use_db: bool = True):
    """إنشاء اتصال آمن (SSL) مع TiDB Cloud."""
    params = {
        "host": DB_HOST,
        "port": DB_PORT,
        "user": DB_USER,
        "password": DB_PASS,
        "cursorclass": pymysql.cursors.DictCursor,
        "ssl": {"ssl": {}},
        "connect_timeout": 10,
        "autocommit": True,
    }
    if use_db:
        params["database"] = DB_NAME
    return pymysql.connect(**params)


def init_db():
    """إنشاء قاعدة البيانات والجداول تلقائياً."""
    # أولاً: محاولة إنشاء قاعدة البيانات إذا لم تكن موجودة
    try:
        conn_root = get_db(use_db=False)
        try:
            with conn_root.cursor() as cur:
                cur.execute(f"CREATE DATABASE IF NOT EXISTS `{DB_NAME}`")
        finally:
            conn_root.close()
    except Exception:
        pass  # في حال كانت القاعدة موجودة مسبقاً ولا توجد صلاحية CREATE DATABASE

    # ثانياً: إنشاء الجداول داخل القاعدة
    conn = get_db(use_db=True)
    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    id VARCHAR(64) PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS project_files (
                    id INT AUTO_INCREMENT PRIMARY KEY,
                    project_id VARCHAR(64) NOT NULL,
                    file_path VARCHAR(512) NOT NULL,
                    content LONGBLOB NOT NULL,
                    INDEX idx_project (project_id)
                )
            """)
    finally:
        conn.close()


def safe_extract_zip_to_db(zip_path: Path, project_id: str) -> list[str]:
    """فك ضغط ZIP بأمان وحفظ كل الملفات داخل TiDB Cloud."""
    extracted_files = []
    conn = get_db(use_db=True)
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = zf.infolist()
            if len(members) > MAX_FILES:
                raise HTTPException(status_code=400, detail="عدد الملفات يتجاوز الحد المسموح (100 ملف).")

            total_size = sum(m.file_size for m in members)
            if total_size > MAX_ZIP_SIZE * 5:
                raise HTTPException(status_code=400, detail="حجم الملفات بعد فك الضغط كبير جداً.")

            with conn.cursor() as cur:
                for member in members:
                    if member.is_dir():
                        continue
                    clean_name = member.filename.replace("\\", "/").lstrip("/")
                    if ".." in clean_name.split("/"):
                        raise HTTPException(status_code=400, detail="تم اكتشاف مسار غير آمن داخل الملف المضغوط.")

                    file_bytes = zf.read(member.filename)
                    cur.execute(
                        "INSERT INTO project_files (project_id, file_path, content) VALUES (%s, %s, %s)",
                        (project_id, clean_name, file_bytes),
                    )
                    extracted_files.append(clean_name)
    finally:
        conn.close()
    return extracted_files


async def send_telegram_message(chat_id: int, text: str, reply_markup: dict | None = None):
    if not BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    async with httpx.AsyncClient(timeout=10) as client:
        await client.post(url, json=payload)


# --- فحص وتهيئة قاعدة البيانات (افتحه مرة واحدة من المتصفح) ---
@app.get("/api/init")
async def api_init():
    try:
        init_db()
        return {"ok": True, "message": f"تم الاتصال بقاعدة البيانات ({DB_NAME}) وإنشاء الجداول بنجاح!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"خطأ في الاتصال أو الصلاحيات: {str(e)}")


# --- Webhook الخاص ببوت تلغرام ---
@app.post("/api/webhook")
async def telegram_webhook(request: Request):
    data = await request.json()
    message = data.get("message")
    if not message:
        return {"ok": True}

    chat_id = message["chat"]["id"]
    text = message.get("text", "")

    if text.startswith("/start"):
        web_url = WEBAPP_URL or f"https://{request.headers.get('host', '')}"
        kb = {
            "inline_keyboard": [
                [{"text": "فتح لوحة الاستضافة", "web_app": {"url": web_url}}]
            ]
        }
        await send_telegram_message(
            chat_id,
            "أهلاً بك! اضغط على الزر أدناه لفتح المتصفح المصغر، رفع ملفات ZIP، واستضافة وتشغيل أكوادك.",
            reply_markup=kb,
        )
    return {"ok": True}


# --- عرض جميع المشاريع المحفوظة ---
@app.get("/api/projects")
async def list_projects():
    init_db()
    conn = get_db(use_db=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, name, created_at FROM projects ORDER BY created_at DESC LIMIT 50")
            rows = cur.fetchall()
            for r in rows:
                r["created_at"] = str(r["created_at"])
            return {"ok": True, "projects": rows}
    finally:
        conn.close()


# --- عرض ملفات مشروع محدد ---
@app.get("/api/projects/{project_id}/files")
async def list_project_files(project_id: str):
    conn = get_db(use_db=True)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT file_path FROM project_files WHERE project_id = %s", (project_id,))
            files = [r["file_path"] for r in cur.fetchall()]
            return {"ok": True, "files": files}
    finally:
        conn.close()


# --- حذف مشروع ---
@app.delete("/api/projects/{project_id}")
async def delete_project(project_id: str):
    conn = get_db(use_db=True)
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM project_files WHERE project_id = %s", (project_id,))
            cur.execute("DELETE FROM projects WHERE id = %s", (project_id,))
        return {"ok": True, "message": "تم حذف المشروع بنجاح."}
    finally:
        conn.close()


# --- رفع وفك ضغط ملف ZIP وحفظه في القاعدة ---
@app.post("/api/upload")
async def upload_zip(file: UploadFile = File(...)):
    if not file.filename or not file.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="يرجى رفع ملف بصيغة .zip فقط.")

    content = await file.read()
    if len(content) > MAX_ZIP_SIZE:
        raise HTTPException(status_code=400, detail="حجم الملف يتجاوز 4MB (حد Vercel).")

    init_db()
    project_id = str(uuid.uuid4())
    project_name = file.filename

    conn = get_db(use_db=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO projects (id, name) VALUES (%s, %s)",
                (project_id, project_name),
            )
    finally:
        conn.close()

    with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp:
        tmp.write(content)
        tmp_path = Path(tmp.name)

    try:
        files = safe_extract_zip_to_db(tmp_path, project_id)
    finally:
        tmp_path.unlink(missing_ok=True)

    return {"ok": True, "session_id": project_id, "name": project_name, "files": files}


class RunRequest(BaseModel):
    session_id: str
    entrypoint: str


# --- جلب الملفات من TiDB وتشغيل الكود ---
@app.post("/api/run")
async def run_code(req: RunRequest):
    conn = get_db(use_db=True)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT file_path, content FROM project_files WHERE project_id = %s",
                (req.session_id,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    if not rows:
        raise HTTPException(status_code=404, detail="المشروع غير موجود أو فارغ.")

    project_dir = (TMP_PROJECTS / req.session_id).resolve()
    project_dir.mkdir(parents=True, exist_ok=True)

    for row in rows:
        dest = (project_dir / row["file_path"]).resolve()
        if project_dir not in dest.parents:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(row["content"])

    entry_path = (project_dir / req.entrypoint).resolve()
    if not entry_path.exists() or project_dir not in entry_path.parents:
        raise HTTPException(status_code=404, detail="ملف التشغيل غير موجود.")

    ext = entry_path.suffix.lower()
    if ext == ".py":
        cmd = ["python3", str(entry_path)]
    elif ext == ".js":
        cmd = ["node", str(entry_path)]
    else:
        raise HTTPException(
            status_code=400,
            detail=f"الامتداد {ext} غير مدعوم للتنفيذ المباشر على Vercel (متاح: .py و .js).",
        )

    try:
        result = subprocess.run(
            cmd,
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            timeout=8,
        )
        output = (result.stdout or "") + (result.stderr or "")
        return {"ok": result.returncode == 0, "output": output or "(لا توجد مخرجات)"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": "توقف التنفيذ لتجاوز المهلة الزمنية (8 ثوانٍ)."}
    except Exception as e:
        return {"ok": False, "output": f"خطأ أثناء التشغيل: {str(e)}"}


@app.get("/api/health")
async def health():
    return {"status": "ok"}
