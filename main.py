from fastapi import FastAPI, UploadFile, File, Request, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
import os
import uuid
from pathlib import Path

from extractor import (
    extract_text_from_pdf,
    extract_tables_from_pdf,
    parse_transactions_from_text,
    transactions_to_dataframe,
)


app = FastAPI()

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
templates   = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))
UPLOAD_DIR  = Path("uploads")
OUTPUT_DIR  = Path("outputs")
MAX_FILE_SIZE_MB    = 10
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024

UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)


def validate_file_id(file_id: str):
    try:
        uuid.UUID(file_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid file ID")


def is_valid_pdf(data: bytes) -> bool:
    return data[:4] == b"%PDF"


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    return templates.TemplateResponse(request, "index.html", {"request": request})


@app.post("/upload")
async def upload(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are allowed")

    contents = await file.read(MAX_FILE_SIZE_BYTES + 1)
    if len(contents) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(status_code=413, detail=f"File too large. Max {MAX_FILE_SIZE_MB} MB")

    if not is_valid_pdf(contents):
        raise HTTPException(status_code=400, detail="File is not a valid PDF")

    file_id    = str(uuid.uuid4())
    input_path = UPLOAD_DIR / f"{file_id}.pdf"
    csv_path   = OUTPUT_DIR / f"{file_id}.csv"
    excel_path = OUTPUT_DIR / f"{file_id}.xlsx"

    try:
        input_path.write_bytes(contents)

        data = []

        
        table_rows = extract_tables_from_pdf(str(input_path))
        if table_rows:
            data = parse_transactions_from_table(table_rows)

        
        
        if not data:
            text = extract_text_from_pdf(str(input_path))
            if text.strip():
                data = parse_transactions_from_text(text)

        if not data:
            raise HTTPException(
                status_code=400,
                detail="No transactions found. The PDF may be scanned or in an unsupported format."
            )

        df = transactions_to_dataframe(data)
        if df.empty:
            raise HTTPException(status_code=400, detail="No data to export")

        df.to_csv(csv_path, index=False)
        df.to_excel(excel_path, index=False)

        return {
            "message":        "Success",
            "row_count":      len(df),
            "download_csv":   f"/download/csv/{file_id}",
            "download_excel": f"/download/excel/{file_id}",
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Processing failed: {str(e)}")
    finally:
        if input_path.exists():
            input_path.unlink()


@app.get("/download/csv/{file_id}")
def download_csv(file_id: str):
    validate_file_id(file_id)
    csv_path = OUTPUT_DIR / f"{file_id}.csv"
    if not csv_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(str(csv_path), media_type="text/csv", filename="transactions.csv")


@app.get("/download/excel/{file_id}")
def download_excel(file_id: str):
    validate_file_id(file_id)
    excel_path = OUTPUT_DIR / f"{file_id}.xlsx"
    if not excel_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(
        str(excel_path),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="transactions.xlsx",
    )