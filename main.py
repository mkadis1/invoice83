import os
import sys
# Zagotovi, da je trenutna mapa v pathu za uvoze na Railwayu
sys.path.append(os.getcwd())
try:
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
except AttributeError:
    pass # In case stdout/stderr doesn't support reconfigure (e.g. non-standard file-like object)

import base64
import tempfile
import zipfile
import xml.etree.ElementTree as ET
import re
import shutil
import uuid
import traceback
from pathlib import Path
from fastapi import FastAPI, HTTPException, UploadFile, File, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import List, Optional
import database
import knjizenje
import uvicorn
import requests
from datetime import datetime
from zoneinfo import ZoneInfo
from PIL import Image
import pytesseract
import pdfplumber

# Pot do Tesseracta (nastavi samo na Windows)
if os.name == 'nt':
    pytesseract.pytesseract.tesseract_cmd = r'C:\Program Files\Tesseract-OCR\tesseract.exe'
from bs4 import BeautifulSoup
import pdf_parser
from pdf_parser import extract_data_from_pdf
try:
    import invoice_ocr
except Exception:
    import traceback
    import sys
    sys.stderr.write("CRITICAL: Failed to import invoice_ocr\n")
    traceback.print_exc(file=sys.stderr)
    sys.stderr.flush()
    # Still raise it to stop the server
    raise
import io
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import smtplib
import threading
import time

app = FastAPI(title="EnterPlan API")

# --- HTTP BASIC AUTH (samo v strežniškem načinu SERVER_MODE=1) ---
_AUTH_ENABLED = os.environ.get("SERVER_MODE") == "1"
_AUTH_USER = os.environ.get("AUTH_USER", "")
_AUTH_PASS = os.environ.get("AUTH_PASS", "")

if _AUTH_ENABLED and _AUTH_USER and _AUTH_PASS:
    from fastapi import Request
    from fastapi.responses import Response as _Response
    import base64 as _base64

    @app.middleware("http")
    async def basic_auth_middleware(request: Request, call_next):
        """Ščiti celotno aplikacijo z Basic Auth — aktivno samo v SERVER_MODE=1."""
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Basic "):
            try:
                decoded = _base64.b64decode(auth_header[6:]).decode("utf-8")
                username, password = decoded.split(":", 1)
                if username == _AUTH_USER and password == _AUTH_PASS:
                    return await call_next(request)
            except Exception:
                pass
        return _Response(
            content="Dostop zavrnjen. Vnesite uporabniško ime in geslo.",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="EnterPlan"'},
        )

def get_now_slo():
    """Vrne trenutni čas v Sloveniji (Europe/Ljubljana) v formatu YYYY-MM-DD HH:MM:SS."""
    return datetime.now(ZoneInfo("Europe/Ljubljana")).strftime("%Y-%m-%d %H:%M:%S")

# --- HEARTBEAT WATCHDOG ---
# Če teče kot strežnik (SERVER_MODE=1), watchdog ne ugasne procesa
if os.environ.get("SERVER_MODE") != "1":
    _last_heartbeat = time.time()
    _HEARTBEAT_TIMEOUT = 300  # Povečano na 300 sekund zaradi throttlinga brskalnikov v ozadju

    def _watchdog():
        """Ozadje: ugasne streznik, ko browser zapre okno."""
        while True:
            time.sleep(5)
            if time.time() - _last_heartbeat > _HEARTBEAT_TIMEOUT:
                msg = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Heartbeat timeout ({_HEARTBEAT_TIMEOUT}s) - ugasam streznik.\n"
                print(msg)
                with open("server_log.txt", "a", encoding="utf-8") as f:
                    f.write(msg)
                import os, signal
                os.kill(os.getpid(), signal.SIGTERM)

    _wd_thread = threading.Thread(target=_watchdog, daemon=True)
    _wd_thread.start()



app.mount("/static", StaticFiles(directory="static"), name="static")

UPLOADS_DIR = Path("uploads")
UPLOADS_DIR.mkdir(exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")

COMPANIES_FILE = "companies.json"

def get_companies_registry():
    if not os.path.exists(COMPANIES_FILE):
        registry = {
            "active_id": "default",
            "items": [{"id": "default", "name": "Privzeto podjetje", "db": "racunovodstvo.db"}]
        }
        with open(COMPANIES_FILE, "w", encoding="utf-8") as f:
            import json
            json.dump(registry, f, indent=4)
        return registry
    with open(COMPANIES_FILE, "r", encoding="utf-8") as f:
        import json
        return json.load(f)

def save_companies_registry(registry):
    with open(COMPANIES_FILE, "w", encoding="utf-8") as f:
        import json
        json.dump(registry, f, indent=4)

@app.on_event("startup")
def startup():
    registry = get_companies_registry()
    active_id = registry.get("active_id", "default")
    active_company = next((c for c in registry["items"] if c["id"] == active_id), registry["items"][0])
    
    database.set_active_db(active_company["db"])
    database.init_db()
    
    # Zagotovi, da obstaja vsaj ena vrstica v nastavitvah
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("INSERT OR IGNORE INTO nastavitve (id, naziv) VALUES (1, 'Moje Podjetje d.o.o.')")
    conn.commit()
    conn.close()

@app.get("/api/companies")
def list_companies():
    return get_companies_registry()

@app.post("/api/companies/switch/{company_id}")
def switch_company(company_id: str):
    registry = get_companies_registry()
    company = next((c for c in registry["items"] if c["id"] == company_id), None)
    if not company:
        raise HTTPException(status_code=404, detail="Podjetje ne obstaja")
    
    registry["active_id"] = company_id
    save_companies_registry(registry)
    database.set_active_db(company["db"])
    database.init_db() # Zagotovimo, da je baza inicirana
    return {"status": "success", "company": company}

@app.post("/api/companies/create")
def create_company(data: dict):
    name = data.get("name")
    if not name:
        raise HTTPException(status_code=400, detail="Ime podjetja je obvezno")
    
    registry = get_companies_registry()
    new_id = f"comp_{uuid.uuid4().hex[:8]}"
    db_name = f"{new_id}.db"
    
    new_company = {"id": new_id, "name": name, "db": db_name}
    registry["items"].append(new_company)
    registry["active_id"] = new_id
    save_companies_registry(registry)
    
    # Iniciraj novo bazo
    database.set_active_db(db_name)
    database.init_db()
    
    # Nastavi začetne podatke za podjetje
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("INSERT OR IGNORE INTO nastavitve (id, naziv) VALUES (1, ?)", (name,))
    conn.commit()
    conn.close()
    
    return {"status": "success", "company": new_company}

@app.get("/")
def read_root():
    from fastapi.responses import HTMLResponse
    try:
        with open("static/index.html", "r", encoding="utf-8") as f:
            return HTMLResponse(content=f.read())
    except Exception as e:
        return HTMLResponse(content=f"<html><body>Napaka pri nalaganju index.html: {str(e)}</body></html>")

@app.get("/api/heartbeat")
def heartbeat():
    """Browser pinguje ta endpoint vsakih 5 sekund. Watchdog se resetira."""
    global _last_heartbeat
    _last_heartbeat = time.time()
    return {"ok": True}

class LlamaSettings(BaseModel):
    learning_mode: bool

# --- Partnerji ---
class Partner(BaseModel):
    id: Optional[int] = None
    naziv: str
    ulica: Optional[str] = None
    postna_stevilka: Optional[str] = None
    kraj: Optional[str] = None
    drzava: Optional[str] = None
    davcna_stevilka: Optional[str] = None
    zavezanec_za_ddv: Optional[bool] = False
    trr: Optional[str] = None
    telefon: Optional[str] = None
    email: Optional[str] = None
    vrsta: Optional[str] = "oba"
    # CRM polja
    status: Optional[str] = "Stranka"
    kategorija: Optional[str] = None
    vir_stranke: Optional[str] = None
    opombe: Optional[str] = None

class PartnerKontakt(BaseModel):
    id: Optional[int] = None
    partner_id: int
    ime_priimek: str
    oddelek: Optional[str] = None
    funkcija: Optional[str] = None
    email: Optional[str] = None
    telefon: Optional[str] = None
    primarni: Optional[bool] = False

class PartnerInterakcija(BaseModel):
    id: Optional[int] = None
    partner_id: int
    datum: Optional[str] = None
    tip: str # 'Klic', 'Sestanek', 'Email', 'Opomba'
    vsebina: Optional[str] = None
    naslednji_korak: Optional[str] = None

class PartnerOpravilo(BaseModel):
    id: Optional[int] = None
    partner_id: int
    naslov: str
    opis: Optional[str] = None
    rok: Optional[str] = None
    status: Optional[str] = "Čaka"
    prioriteta: Optional[str] = "Srednja"

class Nastavitve(BaseModel):
    naziv: Optional[str] = ""
    ulica: Optional[str] = ""
    posta_kraj: Optional[str] = ""
    drzava: Optional[str] = "Slovenija"
    davcna_stevilka: Optional[str] = ""
    zavezanec_za_ddv: Optional[bool] = False
    trr: Optional[str] = ""
    banka: Optional[str] = ""
    email_posiljatelja: Optional[str] = "sim@83.si"
    telefon: Optional[str] = ""
    spletna_stran: Optional[str] = ""
    kratko_ime: Optional[str] = ""
    dvostavno_knjigovodstvo: Optional[bool] = False
    smtp_server: Optional[str] = ""
    smtp_port: Optional[int] = 587
    smtp_username: Optional[str] = ""
    smtp_password: Optional[str] = ""
    smtp_use_tls: Optional[bool] = True
    email_template_racun: Optional[str] = ""
    email_template_ponudba: Optional[str] = ""
    email_template_dobropis: Optional[str] = ""
    email_template_opomin: Optional[str] = ""
    dashboard_config: Optional[str] = None

class PlaciloPovezava(BaseModel):
    dokument_id: int
    znesek: float

class LikvidacijaRequest(BaseModel):
    izpisek_postavka_id: int
    povezave: List[PlaciloPovezava]
    rocni_znesek: float = 0.0  # Ročni del preostanka (npr. vračilo, ki ga ni treba vezati na dokument)
    rocni_opis: str = ""       # Opis ročnega dela (npr. "vračilo", "bančna provizija")

class ManualnaLikvidacijaRequest(BaseModel):
    izpisek_postavka_id: int
    manualna: bool

class EmailRequest(BaseModel):
    priloge_ids: List[int] = []
    to_email: Optional[str] = None

class Konto(BaseModel):
    id: Optional[int] = None
    stevilka: str
    naziv: str
    opis: Optional[str] = ""

class ArtiklStoritev(BaseModel):
    id: Optional[int] = None
    sifra: Optional[str] = None
    vrsta: str = "storitev"   # 'artikel' ali 'storitev'
    naziv: str
    opis: Optional[str] = ""
    enota_mere: Optional[str] = "kos"
    cena_malo: Optional[float] = 0.0
    cena_velo: Optional[float] = 0.0
    stopnja_ddv: Optional[float] = 22.0
    konto: Optional[str] = ""
    aktiven: Optional[bool] = True
    vodi_zalogo: Optional[bool] = False
    zacetna_zaloga: Optional[float] = 0.0

# --- ARTIKLI IN STORITVE ---
def _naslednja_sifra(cursor, vrsta: str) -> str:
    """Generira naslednjo šifro: A001, A002... ali S001, S002..."""
    prefix = "A" if vrsta == "artikel" else "S"
    cursor.execute(
        "SELECT sifra FROM artikli_storitve WHERE vrsta = ? ORDER BY sifra DESC LIMIT 1",
        (vrsta,)
    )
    row = cursor.fetchone()
    if row:
        try:
            num = int(row["sifra"][1:]) + 1
        except Exception:
            num = 1
    else:
        num = 1
    return f"{prefix}{num:03d}"

@app.get("/api/artikli_storitve")
def get_artikli_storitve(vrsta: Optional[str] = None, aktiven: Optional[bool] = None):
    conn = database.get_db()
    cursor = conn.cursor()
    sql = """
        SELECT a.*, IFNULL(SUM(z.kolicina), 0) as zaloga_kolicina
        FROM artikli_storitve a
        LEFT JOIN zaloga z ON a.id = z.artikel_id
        WHERE 1=1
    """
    params = []
    if vrsta:
        sql += " AND a.vrsta = ?"
        params.append(vrsta)
    if aktiven is not None:
        sql += " AND a.aktiven = ?"
        params.append(1 if aktiven else 0)
    
    sql += " GROUP BY a.id ORDER BY a.sifra"
    cursor.execute(sql, params)
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.get("/api/artikli_storitve/search")
def search_artikli_storitve(q: str):
    conn = database.get_db()
    cursor = conn.cursor()
    query = "%" + q + "%"
    cursor.execute("""
        SELECT * FROM artikli_storitve
        WHERE (naziv LIKE ? OR sifra LIKE ? OR opis LIKE ?) AND aktiven = 1
        ORDER BY sifra LIMIT 30
    """, (query, query, query))
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.get("/api/artikli_storitve/{id}")
def get_artikel_storitev(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM artikli_storitve WHERE id = ?", (id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Artikel/storitev ni najden")
    return dict(row)

@app.post("/api/artikli_storitve")
def create_artikel_storitev(a: ArtiklStoritev):
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        sifra = a.sifra if a.sifra else _naslednja_sifra(cursor, a.vrsta)
        cursor.execute("""
            INSERT INTO artikli_storitve (sifra, vrsta, naziv, opis, enota_mere, cena_malo, cena_velo, stopnja_ddv, konto, aktiven, vodi_zalogo)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (sifra, a.vrsta, a.naziv, a.opis, a.enota_mere, a.cena_malo, a.cena_velo, a.stopnja_ddv, a.konto, 1 if a.aktiven else 0, 1 if a.vodi_zalogo else 0))
        new_id = cursor.lastrowid
        
        # Če je podana začetna zaloga, jo vpišemo v tabelo zaloga
        if a.vodi_zalogo and a.zacetna_zaloga and a.zacetna_zaloga != 0:
            cursor.execute("""
                INSERT INTO zaloga (artikel_id, kolicina, datum, opis)
                VALUES (?, ?, ?, ?)
            """, (new_id, a.zacetna_zaloga, datetime.now().strftime("%Y-%m-%d"), "Začetno stanje"))
        
        conn.commit()
    except Exception as e:
        conn.close()
        raise HTTPException(status_code=400, detail=f"Napaka: {str(e)}")
    conn.close()
    return {"status": "success", "id": new_id, "sifra": sifra}

@app.put("/api/artikli_storitve/{id}")
def update_artikel_storitev(id: int, a: ArtiklStoritev):
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            UPDATE artikli_storitve SET vrsta=?, naziv=?, opis=?, enota_mere=?, cena_malo=?, cena_velo=?,
            stopnja_ddv=?, konto=?, aktiven=?, vodi_zalogo=?
            WHERE id = ?
        """, (a.vrsta, a.naziv, a.opis, a.enota_mere, a.cena_malo, a.cena_velo, a.stopnja_ddv, a.konto, 1 if a.aktiven else 0, 1 if a.vodi_zalogo else 0, id))
        conn.commit()
    except Exception as e:
        conn.close()
        raise HTTPException(status_code=400, detail=f"Napaka: {str(e)}")
    conn.close()
    return {"status": "success"}

@app.delete("/api/artikli_storitve/{id}")
def delete_artikel_storitev(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM artikli_storitve WHERE id = ?", (id,))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.post("/api/artikli_storitve/{id}/zaloga")
def adjust_zaloga(id: int, data: dict):
    # data: { kolicina: float, opis: str }
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        kolicina = float(data.get('kolicina', 0))
        opis = data.get('opis', 'Ročna prilagoditev')
        datum = get_now_slo()
        
        cursor.execute("""
            INSERT INTO zaloga (artikel_id, kolicina, datum, opis)
            VALUES (?, ?, ?, ?)
        """, (id, kolicina, datum, opis))
        conn.commit()
    except Exception as e:
        conn.rollback()
        conn.close()
        raise HTTPException(status_code=400, detail=str(e))
    conn.close()
    return {"status": "success"}

# --- PRILOGE ---
@app.post("/api/upload_priloga")
async def upload_priloga(parent_type: str, parent_id: int, file: UploadFile = File(...)):
    ext = Path(file.filename).suffix.lower()
    allowed = {'.pdf', '.jpg', '.jpeg', '.png', '.txt', '.xml'}
    if ext not in allowed:
        raise HTTPException(status_code=400, detail=f"Format {ext} ni dovoljen. Dovoljeni: {', '.join(allowed)}")
    
    unique_name = f"{uuid.uuid4().hex}{ext}"
    dest = UPLOADS_DIR / unique_name
    
    with open(dest, "wb") as f:
        shutil.copyfileobj(file.file, f)
    
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO priloge (parent_type, parent_id, filename, original_name, uploaded_at) VALUES (?, ?, ?, ?, ?)",
        (parent_type, parent_id, unique_name, file.filename, get_now_slo())
    )
    conn.commit()
    new_id = cursor.lastrowid
    conn.close()
    return {"id": new_id, "filename": unique_name, "original_name": file.filename, "url": f"/uploads/{unique_name}"}

@app.get("/api/priloge/{parent_type}/{parent_id}")
def get_priloge(parent_type: str, parent_id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, filename, original_name, uploaded_at FROM priloge WHERE parent_type=? AND parent_id=? ORDER BY uploaded_at",
        (parent_type, parent_id)
    )
    rows = cursor.fetchall()
    conn.close()
    return [{**dict(r), "url": f"/uploads/{r['filename']}"} for r in rows]

@app.delete("/api/priloge/{id}")
def delete_priloga(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT filename FROM priloge WHERE id=?", (id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Priloga ni najdena.")
    try:
        (UPLOADS_DIR / row['filename']).unlink(missing_ok=True)
    except Exception:
        pass
    cursor.execute("DELETE FROM priloge WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return {"status": "deleted"}

@app.get("/api/partnerji")
def get_partnerji():
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM partnerji ORDER BY naziv")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

@app.post("/api/partnerji")
def create_partner(partner: Partner):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO partnerji (naziv, ulica, postna_stevilka, kraj, drzava, davcna_stevilka, zavezanec_za_ddv, trr, telefon, email, vrsta, status, kategorija, vir_stranke, opombe)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (partner.naziv, partner.ulica, partner.postna_stevilka, partner.kraj, partner.drzava, partner.davcna_stevilka, partner.zavezanec_za_ddv, partner.trr, partner.telefon, partner.email, partner.vrsta, partner.status, partner.kategorija, partner.vir_stranke, partner.opombe))
    conn.commit()
    new_id = cursor.lastrowid
    # Vrni celoten partner objekt, da frontend dobi vse podatke (naziv, davcna, trr...)
    cursor2 = conn.cursor()
    cursor2.execute("SELECT * FROM partnerji WHERE id = ?", (new_id,))
    row = cursor2.fetchone()
    conn.close()
    return dict(row)

@app.get("/api/partnerji/detajl/{id}")
def get_partner_detajl(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM partnerji WHERE id = ?", (id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Partner ni najden")
    
    res = dict(row)
    
    # Pridobi še kontakte, interakcije in opravila
    cursor.execute("SELECT * FROM partner_kontakti WHERE partner_id = ? ORDER BY primarni DESC, ime_priimek", (id,))
    res['kontakti'] = [dict(r) for r in cursor.fetchall()]
    
    cursor.execute("SELECT * FROM partner_interakcije WHERE partner_id = ? ORDER BY datum DESC", (id,))
    res['interakcije'] = [dict(r) for r in cursor.fetchall()]
    
    cursor.execute("SELECT * FROM partner_opravila WHERE partner_id = ? ORDER BY rok ASC, prioriteta DESC", (id,))
    res['opravila'] = [dict(r) for r in cursor.fetchall()]
    
    conn.close()
    return res

@app.put("/api/partnerji/{id}")
def update_partner(id: int, partner: Partner):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE partnerji 
        SET naziv=?, ulica=?, postna_stevilka=?, kraj=?, drzava=?, davcna_stevilka=?, zavezanec_za_ddv=?, trr=?, telefon=?, email=?, vrsta=?, status=?, kategorija=?, vir_stranke=?, opombe=?
        WHERE id = ?
    """, (partner.naziv, partner.ulica, partner.postna_stevilka, partner.kraj, partner.drzava, partner.davcna_stevilka, partner.zavezanec_za_ddv, partner.trr, partner.telefon, partner.email, partner.vrsta, partner.status, partner.kategorija, partner.vir_stranke, partner.opombe, id))
    conn.commit()
    conn.close()
    return {"status": "success"}

# --- CRM: KONTAKTI ---
@app.post("/api/partnerji/{id}/kontakti")
def add_kontakt(id: int, k: PartnerKontakt):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO partner_kontakti (partner_id, ime_priimek, oddelek, funkcija, email, telefon, primarni)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (id, k.ime_priimek, k.oddelek, k.funkcija, k.email, k.telefon, k.primarni))
    conn.commit()
    new_id = cursor.lastrowid
    conn.close()
    return {"status": "success", "id": new_id}

@app.put("/api/partnerji/kontakti/{kontakt_id}")
def update_kontakt(kontakt_id: int, k: PartnerKontakt):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE partner_kontakti SET ime_priimek=?, oddelek=?, funkcija=?, email=?, telefon=?, primarni=?
        WHERE id = ?
    """, (k.ime_priimek, k.oddelek, k.funkcija, k.email, k.telefon, k.primarni, kontakt_id))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.delete("/api/partnerji/kontakti/{kontakt_id}")
def delete_kontakt(kontakt_id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM partner_kontakti WHERE id = ?", (kontakt_id,))
    conn.commit()
    conn.close()
    return {"status": "success"}

# --- CRM: INTERAKCIJE ---
@app.post("/api/partnerji/{id}/interakcije")
def add_interakcija(id: int, i: PartnerInterakcija):
    conn = database.get_db()
    cursor = conn.cursor()
    datum = i.datum if i.datum else get_now_slo()
    cursor.execute("""
        INSERT INTO partner_interakcije (partner_id, datum, tip, vsebina, naslednji_korak)
        VALUES (?, ?, ?, ?, ?)
    """, (id, datum, i.tip, i.vsebina, i.naslednji_korak))
    conn.commit()
    new_id = cursor.lastrowid
    conn.close()
    return {"status": "success", "id": new_id}

@app.delete("/api/partnerji/interakcije/{int_id}")
def delete_interakcija(int_id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM partner_interakcije WHERE id = ?", (int_id,))
    conn.commit()
    conn.close()
    return {"status": "success"}

# --- CRM: OPRAVILA ---
@app.post("/api/partnerji/{id}/opravila")
def add_opravilo(id: int, o: PartnerOpravilo):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO partner_opravila (partner_id, naslov, opis, rok, status, prioriteta)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (id, o.naslov, o.opis, o.rok, o.status, o.prioriteta))
    conn.commit()
    new_id = cursor.lastrowid
    conn.close()
    return {"status": "success", "id": new_id}

@app.put("/api/partnerji/opravila/{opr_id}")
def update_opravilo(opr_id: int, o: PartnerOpravilo):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE partner_opravila SET naslov=?, opis=?, rok=?, status=?, prioriteta=?
        WHERE id = ?
    """, (o.naslov, o.opis, o.rok, o.status, o.prioriteta, opr_id))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.delete("/api/partnerji/opravila/{opr_id}")
def delete_opravilo(opr_id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM partner_opravila WHERE id = ?", (opr_id,))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.get("/api/crm/tasks")
def get_all_tasks():
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT o.*, p.naziv as partner_naziv 
        FROM partner_opravila o 
        JOIN partnerji p ON o.partner_id = p.id 
        WHERE o.status != 'Opravljeno'
        ORDER BY o.rok ASC, o.prioriteta DESC LIMIT 20
    """)
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.get("/api/crm/interactions")
def get_all_interactions():
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT i.*, p.naziv as partner_naziv 
        FROM partner_interakcije i 
        JOIN partnerji p ON i.partner_id = p.id 
        ORDER BY i.datum DESC LIMIT 20
    """)
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.get("/api/partnerji/search")
def search_partnerji(q: str):
    conn = database.get_db()
    cursor = conn.cursor()
    # Preiščemo naziv, davčno številko in ulico
    query = "%" + q + "%"
    cursor.execute("""
        SELECT * FROM partnerji 
        WHERE naziv LIKE ? OR davcna_stevilka LIKE ? OR ulica LIKE ?
        ORDER BY naziv LIMIT 20
    """, (query, query, query))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

@app.delete("/api/partnerji/{id}")
def delete_partner(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    
    # Preveri, če ima partner vezane dokumente
    cursor.execute("SELECT COUNT(*) as cnt FROM dokumenti WHERE partner_id = ?", (id,))
    if cursor.fetchone()['cnt'] > 0:
        conn.close()
        raise HTTPException(status_code=400, detail="Partnerja ni mogoče brisati, ker ima vezane dokumente.")
    
    # Preveri, če ima partner vezane bančne izpiske
    cursor.execute("SELECT COUNT(*) as cnt FROM izpiski_postavke WHERE partner_id = ?", (id,))
    if cursor.fetchone()['cnt'] > 0:
        conn.close()
        raise HTTPException(status_code=400, detail="Partnerja ni mogoče brisati, ker ima vezane bančne izpiske.")
        
    cursor.execute("DELETE FROM partnerji WHERE id = ?", (id,))
    conn.commit()
    conn.close()
    return {"status": "success"}


# --- Bizi.si pomožne funkcije ---
@app.get("/api/partnerji/search_bizi")
def search_bizi(q: str):
    """Poišče podjetje na Bizi.si in vrne seznam zadetkov."""
    url = f"https://www.bizi.si/iskanje?q={q}"
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        r = requests.get(url, headers=headers, timeout=10)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, 'html.parser')
        results = []
        rows = soup.select(".b-table-row")
        for row in rows:
            name_el = row.select_one(".b-link-company")
            if not name_el: continue
            cols = row.select(".col")
            if len(cols) < 6: continue
            name = name_el.get_text(strip=True)
            href = name_el['href'] if name_el.has_attr('href') else ""
            link = href if href.startswith("http") else "https://www.bizi.si" + href
            naslov_el = row.select_one('a[href*="openMapTis"]') or cols[2].select_one('a')
            naslov = naslov_el.get_text(strip=True) if naslov_el else cols[2].get_text(strip=True)
            posta_kraj = cols[3].get_text(strip=True)
            davcna_raw = cols[5].get_text(strip=True)
            is_zavezanec = "SI" in davcna_raw
            davcna = davcna_raw.replace("SI", "").strip()
            results.append({
                "naziv": name, "naslov": naslov, "posta_kraj": posta_kraj,
                "davcna_stevilka": davcna, "zavezanec_za_ddv": is_zavezanec, "link": link
            })
        return results
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Napaka pri iskanju na Bizi.si: {str(e)}")

@app.get("/api/partnerji/bizi_detail")
def bizi_detail(url: str):
    """Pridobi podrobne kontaktne podatke in TRR podjetja z Bizi.si."""
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        r = requests.get(url, headers=headers, timeout=10)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, 'html.parser')
        phone_el = soup.select_one("a.i-ostalo-telefon")
        phone = phone_el.get_text(strip=True) if phone_el else ""
        email_el = soup.select_one("#ctl00_ctl00_cphMain_CompanyDetailsTitleBasic1_aMail")
        email = email_el.get_text(strip=True) if email_el else ""
        zavezanec = False
        for label in soup.select(".b-attr-name, .b-attr-label"):
            if "Zavezanec za DDV" in label.get_text(strip=True):
                v = label.find_next_sibling("div", class_="b-attr-value")
                if v and "Da" in v.get_text(): zavezanec = True
                break
        trr = ""
        try:
            r_trr = requests.get(url.rstrip('/') + "/trr-in-blokade/", headers=headers, timeout=5)
            if r_trr.ok:
                soup_trr = BeautifulSoup(r_trr.text, 'html.parser')
                trr_el = soup_trr.select_one("div.b-attr-value-item-trr span.b-attr-value:not(.b-text-line-through)")
                if trr_el: trr = trr_el.get_text(strip=True).replace("IBAN", "").strip()
        except: pass
        return {"telefon": phone, "email": email, "zavezanec_za_ddv": zavezanec, "trr": trr}
    except Exception as e:
        return {"telefon": "", "email": "", "zavezanec_za_ddv": False, "trr": "", "error": str(e)}




# --- Nastavitve ---
@app.get("/api/nastavitve")
def get_nastavitve():
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM nastavitve WHERE id = 1")
    row = cursor.fetchone()
    conn.close()
    
    res = dict(row) if row else {}
    
    # Preveri obstoj logotipa
    active_id = "default"
    if "get_companies_registry" in globals():
        try:
            registry = globals()["get_companies_registry"]()
            active_id = registry.get("active_id", "default")
        except Exception:
            pass
            
    import os
    logo_url = None
    for ext in ['png', 'jpg', 'jpeg', 'gif', 'PNG', 'JPG', 'JPEG', 'GIF']:
        p_comp = f"static/uploads/logo_{active_id}.{ext}"
        if os.path.exists(p_comp):
            logo_url = f"/static/uploads/logo_{active_id}.{ext}"
            break
            
    if not logo_url:
        for ext in ['png', 'jpg', 'jpeg', 'gif', 'PNG', 'JPG', 'JPEG', 'GIF']:
            p_glob = f"static/uploads/logo.{ext}"
            if os.path.exists(p_glob):
                logo_url = f"/static/uploads/logo.{ext}"
                break
                
    res["logo_url"] = logo_url
    return res

@app.post("/api/nastavitve")
@app.put("/api/nastavitve")
def save_nastavitve(n: Nastavitve):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE nastavitve SET 
            naziv=?, ulica=?, posta_kraj=?, drzava=?, davcna_stevilka=?, 
            zavezanec_za_ddv=?, trr=?, banka=?, email_posiljatelja=?, telefon=?, spletna_stran=?,
            kratko_ime=?, dvostavno_knjigovodstvo=?, smtp_server=?, smtp_port=?, smtp_username=?,
            smtp_password=?, smtp_use_tls=?, email_template_racun=?, email_template_ponudba=?, email_template_dobropis=?, email_template_opomin=?,
            dashboard_config=?
        WHERE id = 1
    """, (n.naziv, n.ulica, n.posta_kraj, n.drzava, n.davcna_stevilka, 
          n.zavezanec_za_ddv, n.trr, n.banka, n.email_posiljatelja, n.telefon, n.spletna_stran,
          n.kratko_ime, n.dvostavno_knjigovodstvo, n.smtp_server, n.smtp_port, n.smtp_username,
          n.smtp_password, n.smtp_use_tls, n.email_template_racun, n.email_template_ponudba, n.email_template_dobropis, n.email_template_opomin,
          n.dashboard_config))
    conn.commit()
    conn.close()
    
    # Sinhronizacija z registries.json če imamo kratko_ime
    if n.kratko_ime:
        registry = get_companies_registry()
        active_id = registry.get("active_id")
        for item in registry["items"]:
            if item["id"] == active_id:
                item["name"] = n.kratko_ime
                break
        save_companies_registry(registry)
        
    return {"status": "success"}

@app.get("/api/settings/llama")
def get_llama_settings():
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT vrednost FROM llama_settings WHERE kljuc = 'learning_mode'")
    row = cursor.fetchone()
    conn.close()
    val = row['vrednost'] if row else '0'
    return {"learning_mode": val == '1'}

@app.post("/api/settings/llama")
def save_llama_settings(settings: LlamaSettings):
    conn = database.get_db()
    cursor = conn.cursor()
    val = '1' if settings.learning_mode else '0'
    cursor.execute("INSERT OR REPLACE INTO llama_settings (kljuc, vrednost) VALUES ('learning_mode', ?)", (val,))
    conn.commit()
    conn.close()
    return {"status": "success"}

# --- Kontni načrt ---
@app.get("/api/konti")
def get_konti():
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM kontni_nacrt ORDER BY stevilka")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

@app.post("/api/konti")
def create_konto(k: Konto):
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT INTO kontni_nacrt (stevilka, naziv, opis) VALUES (?, ?, ?)", (k.stevilka, k.naziv, k.opis))
        conn.commit()
    except Exception as e:
        conn.close()
        raise HTTPException(status_code=400, detail=f"Napaka pri dodajanju konta: {str(e)}")
    conn.close()
    return {"status": "success", "id": cursor.lastrowid}

@app.put("/api/konti/{id}")
def update_konto(id: int, k: Konto):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE kontni_nacrt SET stevilka=?, naziv=?, opis=? WHERE id = ?", (k.stevilka, k.naziv, k.opis, id))
    conn.commit()
    conn.close()
    return {"status": "success"}

# --- LIKVIDACIJA (Povezovanje plačil) ---
def get_sum_delna_placila(delna_placila_str):
    if not delna_placila_str:
        return 0.0
    try:
        import json
        data = json.loads(delna_placila_str)
        if isinstance(data, list):
            return sum(float(item.get('znesek', 0.0) or 0.0) for item in data)
    except:
        pass
    return 0.0

@app.get("/api/likvidacija/odprte_postavke/{partner_id}")
def get_odprte_postavke(partner_id: int, tip_prometa: str = None):
    conn = database.get_db()
    cursor = conn.cursor()

    # Določimo veljavne tipe glede na smer prometa:
    # PRILIV (dobro)  → plačilo od kupca → iščemo izdane račune in dobropise
    # ODLIV  (breme)  → plačilo dobavitelju → iščemo prejete račune in prejete dobropise
    if tip_prometa == 'dobro':
        tipi = ('izdani_racuni', 'dobropisi')
    elif tip_prometa == 'breme':
        tipi = ('prejeti_racuni', 'prejeti_dobropisi')
    else:
        tipi = ('izdani_racuni', 'prejeti_racuni', 'dobropisi', 'prejeti_dobropisi')

    placeholders = ','.join('?' * len(tipi))
    # Poiščemo račune, ki niso popolnoma plačani
    cursor.execute(f"""
        SELECT d.id, d.tip, d.stevilka, d.datum_izdaje, d.datum_zapadlosti, d.znesek_skupaj, d.status, d.delna_placila, d.delno_placano_znesek,
               p.naziv as partner_naziv,
               IFNULL((SELECT SUM(znesek) FROM placila_povezave WHERE dokument_id = d.id), 0) as placano_znesek
         FROM dokumenti d
        LEFT JOIN partnerji p ON d.partner_id = p.id
        WHERE d.partner_id = ? AND d.tip IN ({placeholders})
        ORDER BY d.datum_zapadlosti ASC
    """, (partner_id, *tipi))
    rows = cursor.fetchall()
    conn.close()
    
    result = []
    for r in rows:
        d = dict(r)
        manual_sum = get_sum_delna_placila(d.get('delna_placila'))
        d['placano_znesek'] = round(max(d['placano_znesek'] or 0.0, d.get('delno_placano_znesek') or 0.0) + manual_sum, 2)
        d['preostanek'] = round(d['znesek_skupaj'] - d['placano_znesek'], 2)
        if d['preostanek'] > 0:
            result.append(d)
    return result

@app.get("/api/likvidacija/iskanje_racunov")
def iskanje_racunov(q: str, tip_prometa: str = None):
    conn = database.get_db()
    cursor = conn.cursor()

    if tip_prometa == 'dobro':
        tipi = ('izdani_racuni', 'dobropisi')
    elif tip_prometa == 'breme':
        tipi = ('prejeti_racuni', 'prejeti_dobropisi')
    else:
        tipi = ('izdani_racuni', 'prejeti_racuni', 'dobropisi', 'prejeti_dobropisi')

    placeholders = ','.join('?' * len(tipi))
    cursor.execute(f"""
        SELECT d.id, d.tip, d.stevilka, d.datum_izdaje, d.datum_zapadlosti, d.znesek_skupaj, d.status, d.delna_placila, d.delno_placano_znesek,
               p.naziv as partner_naziv,
               IFNULL((SELECT SUM(znesek) FROM placila_povezave WHERE dokument_id = d.id), 0) as placano_znesek
        FROM dokumenti d
        LEFT JOIN partnerji p ON d.partner_id = p.id
        WHERE (d.stevilka LIKE ? OR p.naziv LIKE ?)
          AND d.tip IN ({placeholders})
        ORDER BY d.datum_zapadlosti ASC
    """, (f"%{q}%", f"%{q}%", *tipi))
    rows = cursor.fetchall()
    conn.close()
    
    result = []
    for r in rows:
        d = dict(r)
        manual_sum = get_sum_delna_placila(d.get('delna_placila'))
        d['placano_znesek'] = round(max(d['placano_znesek'] or 0.0, d.get('delno_placano_znesek') or 0.0) + manual_sum, 2)
        d['preostanek'] = round(d['znesek_skupaj'] - d['placano_znesek'], 2)
        # Pri ročnem iskanju vrnemo vse ujemajoče se račune, tudi že plačane, da jih je mogoče povezati
        result.append(d)
    return result

@app.get("/api/likvidacija/povezave/{izpisek_postavka_id}")
def get_povezave_postavke(izpisek_postavka_id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT pp.*, d.stevilka, d.tip, d.datum_izdaje, p.naziv as partner_naziv
        FROM placila_povezave pp
        JOIN dokumenti d ON pp.dokument_id = d.id
        LEFT JOIN partnerji p ON d.partner_id = p.id
        WHERE pp.izpisek_postavka_id = ?
    """, (izpisek_postavka_id,))
    rows = cursor.fetchall()
    # Vrnemo tudi ročni znesek in opis iz postavke
    cursor.execute(
        "SELECT rocni_znesek, rocni_opis FROM izpiski_postavke WHERE id = ?",
        (izpisek_postavka_id,)
    )
    ip_row = cursor.fetchone()
    conn.close()
    result = [dict(r) for r in rows]
    rocni_znesek = (ip_row['rocni_znesek'] or 0.0) if ip_row else 0.0
    rocni_opis = (ip_row['rocni_opis'] or '') if ip_row else ''
    return {"povezave": result, "rocni_znesek": rocni_znesek, "rocni_opis": rocni_opis}


def extract_sklic_from_namen(namen: str) -> str:
    if not namen:
        return ""
    import re
    # Match standard SIXX sklic formats, e.g. SI12 2602011739412 or SI00-12345 or RF12 12345
    match = re.search(r'\b(SI\d{2}[-\s]?\d+([-\s]\d+)*)\b', namen, re.IGNORECASE)
    if match:
        return match.group(1).strip()
    match = re.search(r'\b(RF\d{2}[-\s]?\d+([-\s]\d+)*)\b', namen, re.IGNORECASE)
    if match:
        return match.group(1).strip()
    
    # Check for any other string starting with "SI" or "RF" and numbers
    match = re.search(r'\b(SI\d{2,12})\b', namen, re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return ""

@app.post("/api/likvidacija/povezi")
def povezi_placilo(req: LikvidacijaRequest):
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        # 1. Pobrišemo obstoječe povezave za to postavko (če obstajajo)
        # Najprej dobimo id-je dokumentov, ki so bili vključeni, da jim kasneje posodobimo status
        cursor.execute("SELECT dokument_id FROM placila_povezave WHERE izpisek_postavka_id = ?", (req.izpisek_postavka_id,))
        old_doc_ids = [r['dokument_id'] for r in cursor.fetchall()]
        
        cursor.execute("DELETE FROM placila_povezave WHERE izpisek_postavka_id = ?", (req.izpisek_postavka_id,))
        
        # 2. Shranimo rocni_znesek; ce je > 0, ohranimo manualna_likvidacija=1 (mesana likvidacija)
        rocni_znesek = round(req.rocni_znesek or 0.0, 2)
        manualna = 1 if rocni_znesek > 0.001 else 0
        cursor.execute(
            "UPDATE izpiski_postavke SET manualna_likvidacija = ?, rocni_znesek = ?, rocni_opis = ? WHERE id = ?",
            (manualna, rocni_znesek, req.rocni_opis or '', req.izpisek_postavka_id)
        )
        

        # 3. Vstavimo nove povezave
        new_doc_ids = []
        for p in req.povezave:
            if p.znesek > 0:
                cursor.execute("""
                    INSERT INTO placila_povezave (izpisek_postavka_id, dokument_id, znesek)
                    VALUES (?, ?, ?)
                """, (req.izpisek_postavka_id, p.dokument_id, p.znesek))
                new_doc_ids.append(p.dokument_id)
        
        # 3. Posodobitev statusov vseh vpletenih dokumentov (starih in novih)
        statement_date = None
        cursor.execute("""
            SELECT ig.datum 
            FROM izpiski_postavke ip
            JOIN izpiski_glava ig ON ip.izpisek_id = ig.id
            WHERE ip.id = ?
        """, (req.izpisek_postavka_id,))
        s_row = cursor.fetchone()
        if s_row:
            statement_date = s_row['datum']

        all_affected = list(set(old_doc_ids + new_doc_ids))
        for doc_id in all_affected:
            # Izračunamo skupno plačano vrednost za ta dokument
            cursor.execute("SELECT SUM(znesek) as skupaj_placano FROM placila_povezave WHERE dokument_id = ?", (doc_id,))
            placano = cursor.fetchone()['skupaj_placano'] or 0
            
            # Pridobimo znesek prvega plačila, ostala delna plačila in trenutni sklic
            cursor.execute("SELECT znesek_skupaj, delno_placano_znesek, delna_placila, datum_placila, nacin_placila, sklic FROM dokumenti WHERE id = ?", (doc_id,))
            doc_row = cursor.fetchone()
            if not doc_row:
                continue
            skupaj = doc_row['znesek_skupaj'] or 0.0
            delno_placano_znesek = doc_row['delno_placano_znesek'] or 0.0
            manual_sum = get_sum_delna_placila(doc_row['delna_placila'])
            doc_sklic = doc_row['sklic'] or ''
            
            vse_skupaj_placano = max(placano, delno_placano_znesek) + manual_sum
            
            status = 'neplačano'
            doc_datum_placila = doc_row['datum_placila']
            doc_nacin_placila = doc_row['nacin_placila']
            
            if vse_skupaj_placano >= skupaj - 0.001: # Toleranca za decimalke
                status = 'plačano'
                if statement_date:
                    doc_datum_placila = statement_date
                    doc_nacin_placila = 'TRR'
                    delno_placano_znesek = placano
            elif vse_skupaj_placano > 0:
                status = 'delno plačano'
                if statement_date:
                    doc_datum_placila = statement_date
                    doc_nacin_placila = 'TRR'
                    delno_placano_znesek = placano
            else:
                status = 'neplačano'
                doc_datum_placila = None
                doc_nacin_placila = None
                delno_placano_znesek = 0.0

            # Poskusimo razbrati sklic iz namen postavke banke
            cursor.execute("""
                SELECT ip.namen 
                FROM placila_povezave pp
                JOIN izpiski_postavke ip ON pp.izpisek_postavka_id = ip.id
                WHERE pp.dokument_id = ?
            """, (doc_id,))
            p_rows = cursor.fetchall()
            extracted_sklic = ""
            for pr in p_rows:
                sk = extract_sklic_from_namen(pr['namen'])
                if sk:
                    extracted_sklic = sk
                    break
            if extracted_sklic:
                doc_sklic = extracted_sklic
            
            cursor.execute("""
                UPDATE dokumenti 
                SET status = ?, datum_placila = ?, nacin_placila = ?, delno_placano_znesek = ?, sklic = ? 
                WHERE id = ?
            """, (status, doc_datum_placila, doc_nacin_placila, delno_placano_znesek, doc_sklic, doc_id))
            
        conn.commit()
        conn.close()
        return {"status": "success"}
    except Exception as e:
        if 'conn' in locals(): conn.close()
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/likvidacija/manualna")
def manualna_likvidacija(req: ManualnaLikvidacijaRequest):
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("UPDATE izpiski_postavke SET manualna_likvidacija = ? WHERE id = ?", (1 if req.manualna else 0, req.izpisek_postavka_id))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()
@app.delete("/api/konti/{id}")
def delete_konto(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM kontni_nacrt WHERE id = ?", (id,))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.post("/api/nastavitve/logo")
async def upload_logo(file: UploadFile = File(...)):
    # Shranimo logotip v static mapo
    try:
        content = await file.read()
        import os
        if not os.path.exists("static/uploads"):
            os.makedirs("static/uploads")
        
        # Podpiramo samo pogoste formate
        ext = file.filename.split('.')[-1].lower()
        if ext not in ['png', 'jpg', 'jpeg', 'gif']:
            raise HTTPException(status_code=400, detail="Nepodprt format slike.")
            
        active_id = "default"
        if "get_companies_registry" in globals():
            try:
                registry = globals()["get_companies_registry"]()
                active_id = registry.get("active_id", "default")
            except Exception:
                pass
                
        # Izbrišemo prejšnje logotipe te firme z vsemi podprtimi končnicami, da se izognemo duplikatom
        for e in ['png', 'jpg', 'jpeg', 'gif', 'PNG', 'JPG', 'JPEG', 'GIF']:
            old_p = f"static/uploads/logo_{active_id}.{e}"
            if os.path.exists(old_p):
                try: os.remove(old_p)
                except: pass
                
        file_path = f"static/uploads/logo_{active_id}.{ext}"
        with open(file_path, "wb") as f:
            f.write(content)
            
        return {"status": "success", "path": f"/static/uploads/logo_{active_id}.{ext}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/nastavitve/logo")
def delete_logo():
    try:
        active_id = "default"
        if "get_companies_registry" in globals():
            try:
                registry = globals()["get_companies_registry"]()
                active_id = registry.get("active_id", "default")
            except Exception:
                pass
                
        import os
        deleted = False
        for ext in ['png', 'jpg', 'jpeg', 'gif', 'PNG', 'JPG', 'JPEG', 'GIF']:
            p = f"static/uploads/logo_{active_id}.{ext}"
            if os.path.exists(p):
                try:
                    os.remove(p)
                    deleted = True
                except:
                    pass
        # preveri še globalnega
        for ext in ['png', 'jpg', 'jpeg', 'gif', 'PNG', 'JPG', 'JPEG', 'GIF']:
            p = f"static/uploads/logo.{ext}"
            if os.path.exists(p):
                try:
                    os.remove(p)
                    deleted = True
                except:
                    pass
                    
        return {"status": "success", "deleted": deleted}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# =============================================
# UJP B2B NASTAVITVE IN POŠILJANJE E-RAČUNOV
# =============================================

UJP_CERTS_DIR = Path("ujp_certs")
UJP_CERTS_DIR.mkdir(exist_ok=True)

@app.post("/api/nastavitve/ujp_cert")
async def upload_ujp_cert(file: UploadFile = File(...)):
    """Naloži sistemsko digitalno potrdilo (.p12/.pfx) za UJP B2B."""
    try:
        content = await file.read()
        ext = file.filename.split('.')[-1].lower()
        if ext not in ['p12', 'pfx']:
            raise HTTPException(status_code=400, detail="Podprte so samo datoteke .p12 ali .pfx")
        
        # Shranimo potrdilo varno v ujp_certs/ mapo
        cert_filename = f"ujp_cert.{ext}"
        cert_path = UJP_CERTS_DIR / cert_filename
        with open(cert_path, "wb") as f:
            f.write(content)
        
        # Shranimo pot v bazo
        conn = database.get_db()
        cursor = conn.cursor()
        cursor.execute("UPDATE nastavitve SET ujp_cert_path=? WHERE id=1", (str(cert_path),))
        conn.commit()
        conn.close()
        
        return {"status": "success", "filename": cert_filename}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/nastavitve/ujp_settings")
def save_ujp_settings(data: dict):
    """Shrani UJP B2B nastavitve (geslo potrdila, testni način)."""
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE nastavitve SET ujp_cert_password=?, ujp_test_mode=? WHERE id=1",
        (data.get("ujp_cert_password", ""), 1 if data.get("ujp_test_mode", True) else 0)
    )
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.get("/api/nastavitve/ujp_status")
def get_ujp_status():
    """Vrne status UJP B2B nastavitev (ali je potrdilo naloženo)."""
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT ujp_cert_path, ujp_cert_password, ujp_test_mode FROM nastavitve WHERE id=1")
    row = cursor.fetchone()
    conn.close()
    if not row:
        return {"cert_loaded": False, "test_mode": True}
    cert_path = row["ujp_cert_path"] or ""
    cert_loaded = bool(cert_path and os.path.exists(cert_path))
    return {
        "cert_loaded": cert_loaded,
        "cert_filename": os.path.basename(cert_path) if cert_loaded else None,
        "test_mode": bool(row["ujp_test_mode"] if row["ujp_test_mode"] is not None else 1)
    }

@app.delete("/api/nastavitve/ujp_cert")
def delete_ujp_cert():
    """Izbriše naloženo UJP digitalno potrdilo."""
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT ujp_cert_path FROM nastavitve WHERE id=1")
    row = cursor.fetchone()
    if row and row["ujp_cert_path"]:
        try:
            if os.path.exists(row["ujp_cert_path"]):
                os.remove(row["ujp_cert_path"])
        except:
            pass
    cursor.execute("UPDATE nastavitve SET ujp_cert_path=NULL WHERE id=1")
    conn.commit()
    conn.close()
    return {"status": "success"}

def _generate_ujp_soap_envelope(xml_content: bytes, stevilka: str) -> str:
    """Generira SOAP ovojnico za pošiljanje e-računa na UJP B2B."""
    import base64
    encoded = base64.b64encode(xml_content).decode('utf-8')
    return f"""<?xml version="1.0" encoding="utf-8"?>
<soap12:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                 xmlns:xsd="http://www.w3.org/2001/XMLSchema"
                 xmlns:soap12="http://www.w3.org/2003/05/soap-envelope">
  <soap12:Body>
    <SendInvoice xmlns="http://ujpnet.ujp.gov.si/b2b/">
      <invoiceData>{encoded}</invoiceData>
      <fileName>eslog_{stevilka}.xml</fileName>
    </SendInvoice>
  </soap12:Body>
</soap12:Envelope>"""

@app.post("/api/dokumenti/posji_ujp/{id}")
def poslji_na_ujp(id: int):
    """Pošlje izdani račun neposredno na UJP B2B vmesnik."""
    conn = database.get_db()
    cursor = conn.cursor()
    
    # Pridobi nastavitve
    cursor.execute("SELECT ujp_cert_path, ujp_cert_password, ujp_test_mode FROM nastavitve WHERE id=1")
    settings = cursor.fetchone()
    if not settings or not settings["ujp_cert_path"]:
        conn.close()
        raise HTTPException(status_code=400, detail="UJP digitalno potrdilo ni naloženo. Naložite ga v Nastavitve → UJP e-Račun.")
    
    cert_path = settings["ujp_cert_path"]
    cert_password = settings["ujp_cert_password"] or ""
    test_mode = bool(settings["ujp_test_mode"] if settings["ujp_test_mode"] is not None else 1)
    
    if not os.path.exists(cert_path):
        conn.close()
        raise HTTPException(status_code=400, detail="Datoteka digitalnega potrdila ne obstaja. Naložite jo znova v nastavitve.")
    
    # Pridobi podatke o računu
    cursor.execute("SELECT * FROM dokumenti WHERE id=?", (id,))
    inv = cursor.fetchone()
    if not inv:
        conn.close()
        raise HTTPException(status_code=404, detail="Račun ni najden.")
    if inv["tip"] != "izdani_racuni":
        conn.close()
        raise HTTPException(status_code=400, detail="Na UJP je mogoče pošiljati samo izdane račune.")
    
    cursor.execute("SELECT * FROM partnerji WHERE id=?", (inv["partner_id"],))
    partner = cursor.fetchone()
    partner_dict = dict(partner) if partner else {"naziv": "Neznan", "ulica": "", "postna_stevilka": "", "kraj": "", "drzava": "Slovenija", "davcna_stevilka": "", "zavezanec_za_ddv": 0, "trr": ""}
    
    cursor.execute("SELECT * FROM dokumenti_postavke WHERE dokument_id=?", (id,))
    items = [dict(r) for r in cursor.fetchall()]
    
    cursor.execute("SELECT * FROM nastavitve WHERE id=1")
    company = cursor.fetchone()
    conn.close()
    
    # Generiraj e-SLOG XML
    xml_content = generate_eslog_xml(dict(inv), dict(company), partner_dict, items)
    stevilka = inv["stevilka"]
    
    # Pripravi SOAP ovojnico
    soap_body = _generate_ujp_soap_envelope(xml_content, stevilka)
    
    # Endpoint (testni ali produkcijski)
    if test_mode:
        endpoint = "https://betaujpnet.ujp.gov.si/b2b/service.svc"
    else:
        endpoint = "https://ujpnet.ujp.gov.si/b2b/service.svc"
    
    # Izvleči PEM certifikat in ključ iz .p12 datoteke
    try:
        from cryptography.hazmat.primitives.serialization import pkcs12, Encoding, PrivateFormat, NoEncryption
        from cryptography.hazmat.primitives.serialization.pkcs12 import load_key_and_certificates
        import tempfile
        
        with open(cert_path, "rb") as f:
            p12_data = f.read()
        
        password_bytes = cert_password.encode("utf-8") if cert_password else None
        private_key, certificate, _ = load_key_and_certificates(p12_data, password_bytes)
        
        # Zapišemo začasne PEM datoteke za requests
        with tempfile.NamedTemporaryFile(suffix=".pem", delete=False) as cert_pem_file:
            cert_pem_file.write(certificate.public_bytes(Encoding.PEM))
            cert_pem_path = cert_pem_file.name
        
        with tempfile.NamedTemporaryFile(suffix=".pem", delete=False) as key_pem_file:
            key_pem_file.write(private_key.private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption()))
            key_pem_path = key_pem_file.name
        
        # Pošlji SOAP zahtevek z mTLS
        headers = {
            "Content-Type": "application/soap+xml; charset=utf-8",
            "SOAPAction": "http://ujpnet.ujp.gov.si/b2b/IService/SendInvoice"
        }
        response = requests.post(
            endpoint,
            data=soap_body.encode("utf-8"),
            headers=headers,
            cert=(cert_pem_path, key_pem_path),
            timeout=30,
            verify=True
        )
        
        # Počistimo začasne datoteke
        try:
            os.unlink(cert_pem_path)
            os.unlink(key_pem_path)
        except:
            pass
        
        # Zabeležimo rezultat
        status = "success" if response.status_code == 200 else "error"
        odgovor = response.text[:2000] if response.text else str(response.status_code)
        
        conn2 = database.get_db()
        cursor2 = conn2.cursor()
        cursor2.execute(
            "INSERT INTO ujp_log (dokument_id, stevilka, status, odgovor) VALUES (?,?,?,?)",
            (id, stevilka, status, odgovor)
        )
        conn2.commit()
        conn2.close()
        
        if response.status_code == 200:
            return {"status": "success", "message": f"Račun {stevilka} je bil uspešno poslan na UJP{' (testno okolje)' if test_mode else ''}.", "odgovor": odgovor}
        else:
            raise HTTPException(status_code=400, detail=f"UJP je vrnil napako {response.status_code}: {odgovor[:500]}")
    
    except HTTPException:
        raise
    except ImportError:
        raise HTTPException(status_code=500, detail="Manjka knjižnica 'cryptography'. Zaženite: pip install cryptography")
    except Exception as e:
        # Zabeležimo napako
        try:
            conn3 = database.get_db()
            cursor3 = conn3.cursor()
            cursor3.execute(
                "INSERT INTO ujp_log (dokument_id, stevilka, status, odgovor) VALUES (?,?,?,?)",
                (id, str(inv.get("stevilka", "")), "error", str(e)[:2000])
            )
            conn3.commit()
            conn3.close()
        except:
            pass
        raise HTTPException(status_code=500, detail=f"Napaka pri pošiljanju: {str(e)}")

@app.get("/api/ujp_log")
def get_ujp_log():
    """Vrne dnevnik pošiljanj na UJP."""
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM ujp_log ORDER BY id DESC LIMIT 100")
        rows = cursor.fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception:
        conn.close()
        return []

def izracunaj_kontrolno_stevilko(stevilka_str):
    """
    Izračun kontrolne številke po modulu 97 (ISO 7064 MOD 97-10).
    Uporablja se za slovenske sklice SI12 (v nekaterih modulih).
    """
    # Odstrani vse ne-številčne znake
    s = "".join(filter(str.isdigit, stevilka_str))
    if not s:
        return "00"
    
    # Številka mora biti dolga do 13 mest
    s = s[:13]
    # Izračun: 98 - (številka * 100 % 97)
    try:
        n = int(s)
        res = (n * 100) % 97
        k = 98 - res
        return f"{k:02d}"
    except:
        return "00"

def format_money(val):
    if val is None: val = 0.0
    return f"{val:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €"

# --- PDF GENERATOR (fpdf2) ---
def generate_pdf_invoice(invoice_data, company_data, partner_data, items):
    from fpdf import FPDF
    import os
    import tempfile
    import qrcode

    class PDF(FPDF):
        def header(self):
            active_id = "default"
            if "get_companies_registry" in globals():
                try:
                    registry = globals()["get_companies_registry"]()
                    active_id = registry.get("active_id", "default")
                except Exception:
                    pass
            
            # Iskanje logotipa - preverimo vse možne končnice (podjetju-lasten ali globalni)
            logo_path = None
            for ext in ['png', 'jpg', 'jpeg', 'gif', 'PNG', 'JPG', 'JPEG', 'GIF']:
                p = f"static/uploads/logo_{active_id}.{ext}"
                if os.path.exists(p):
                    logo_path = p
                    break
            if not logo_path:
                for ext in ['png', 'jpg', 'jpeg', 'gif', 'PNG', 'JPG', 'JPEG', 'GIF']:
                    p = f"static/uploads/logo.{ext}"
                    if os.path.exists(p):
                        logo_path = p
                        break
            
            if logo_path:
                # Če logotip obstaja, narišemo samo sliko
                self.image(logo_path, 10, 8, 40)
            else:
                # Če logotipa ni, izrišemo tekstovni logotip
                self.set_font('DejaVu', 'B', 24)
                self.set_text_color(0, 0, 0)
                self.cell(15, 10, 'SIM', ln=0)
                self.set_text_color(230, 0, 0)
                self.cell(15, 10, '83', ln=0)
            
            self.set_draw_color(0, 74, 153)
            self.set_line_width(0.5)
            self.line(10, 30, 200, 30)
            
            # PREPREČEVANJE PREKRIVANJA: premaknemo kazalec pod črto!
            self.set_y(35)


    pdf = PDF()
    # Registracija fonta DejaVu
    pdf.add_font('DejaVu', '', 'DejaVuSans.ttf')
    pdf.add_font('DejaVu', 'B', 'DejaVuSans-Bold.ttf')
    pdf.add_font('DejaVu', 'I', 'DejaVuSans.ttf')
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()
    
    # Naslov računa (Desno poravnano, večji font)
    title = "RAČUN št."
    if invoice_data.get('tip') == 'ponudba' or invoice_data.get('tip') == 'ponudbe':
        title = "PONUDBA št."
    elif invoice_data.get('tip') == 'dobropis' or invoice_data.get('tip') == 'dobropisi':
        title = "DOBROPIS št."
        
    pdf.set_font('DejaVu', 'B', 16)
    pdf.set_text_color(25, 42, 86) # Temno modra
    pdf.cell(0, 10, f"{title} {invoice_data.get('stevilka', '')}", ln=1, align='R')
    pdf.set_text_color(0, 0, 0)
    
    def f_date(d):
        if not d: return d
        parts = d.split('-')
        if len(parts) == 3: return f"{parts[2]}.{parts[1]}.{parts[0]}"
        return d


    # Pošiljatelj (Levo)
    pdf.set_xy(10, 55)
    pdf.set_font('DejaVu', 'B', 10)
    pdf.cell(90, 5, 'IZDAJATELJ:', ln=1)
    pdf.set_font('DejaVu', '', 9)
    pdf.cell(90, 4, company_data.get('naziv', ''), ln=1)
    pdf.cell(90, 4, company_data.get('ulica', ''), ln=1)
    pdf.cell(90, 4, company_data.get('posta_kraj', ''), ln=1)
    # K1 — ZDDV-1, čl. 82: DDV-ID izdajatelja z "SI" predpono za zavezance
    company_davcna_raw = company_data.get('davcna_stevilka', '') or ''
    if company_data.get('zavezanec_za_ddv') and company_davcna_raw:
        company_davcna_clean = re.sub(r'[^0-9]', '', company_davcna_raw)
        pdf.cell(90, 4, f"ID za DDV: SI{company_davcna_clean}", ln=1)
    elif company_davcna_raw:
        pdf.cell(90, 4, f"Davčna št.: {company_davcna_raw}", ln=1)
    if company_data.get('trr'):
        pdf.cell(90, 4, f"TRR: {company_data.get('trr', '')}", ln=1)

    # Prejemnik (Desno)
    pdf.set_xy(110, 55)
    pdf.set_font('DejaVu', 'B', 10)
    pdf.cell(90, 5, 'PREJEMNIK:', ln=1, align='R')
    pdf.set_font('DejaVu', '', 9)
    pdf.set_xy(110, 60)
    # ZDDV-1, čl. 82: DDV-ID kupca — SI + čiščena davčna za zavezance
    partner_davcna_raw = partner_data.get('davcna_stevilka', '') or ''
    if partner_data.get('zavezanec_za_ddv') and partner_davcna_raw:
        partner_davcna_clean = re.sub(r'[^0-9]', '', partner_davcna_raw)
        partner_ddv_vrstica = f"ID za DDV: SI{partner_davcna_clean}"
    elif partner_davcna_raw:
        partner_ddv_vrstica = f"Davčna št.: {partner_davcna_raw}"
    else:
        partner_ddv_vrstica = ""
    prejemnik_vrstice = f"{partner_data.get('naziv', '')}\n{partner_data.get('ulica', '')}\n{partner_data.get('postna_stevilka', '')} {partner_data.get('kraj', '')}\n{partner_data.get('drzava', 'Slovenija')}"
    if partner_ddv_vrstica:
        prejemnik_vrstice += f"\n{partner_ddv_vrstica}"
    pdf.multi_cell(90, 4, prejemnik_vrstice, align='R')

    # Datumi - pod prejemnikom, desno (ne prekrivajo s prejem. blokom)
    d_od = invoice_data.get('datum_storitve_od', '')
    d_do = invoice_data.get('datum_storitve_do', '')
    dates_y = pdf.get_y() + 2
    pdf.set_font('DejaVu', '', 8)
    pdf.set_text_color(80, 80, 80)
    pdf.set_xy(110, dates_y); pdf.cell(90, 4, f"Datum izdaje: {invoice_data.get('datum_izdaje', '')}", align='R'); dates_y += 4
    pdf.set_xy(110, dates_y); pdf.cell(90, 4, f"Datum zapadlosti: {invoice_data.get('datum_zapadlosti', '')}", align='R'); dates_y += 4
    if d_od and d_do:
        pdf.set_xy(110, dates_y); pdf.cell(90, 4, f"Obdobje storitve: {f_date(d_od)} - {f_date(d_do)}", align='R')
    elif d_od:
        pdf.set_xy(110, dates_y); pdf.cell(90, 4, f"Datum storitve: {f_date(d_od)}", align='R')
    pdf.set_text_color(0, 0, 0)

    pdf.set_y(105)
    
    # Tabela postavk
    pdf.set_fill_color(230, 230, 230)
    pdf.set_font('DejaVu', 'B', 9)
    # Header cells
    # Header cells - Adjusted widths to fit Discount
    is_zavezanec = bool(company_data.get('zavezanec_za_ddv', False))
    if is_zavezanec:
        pdf.cell(75, 8, 'Opis storitve/izdelka', 1, 0, 'L', True)
        pdf.cell(12, 8, 'Kol.', 1, 0, 'C', True)
        pdf.cell(13, 8, 'EM', 1, 0, 'C', True)
        # ZDDV-1, čl. 82: cena na enoto mora biti jasno označena kot brez DDV
        pdf.cell(25, 8, 'Cena/en.b.DDV', 1, 0, 'R', True)
        pdf.cell(15, 8, 'Pop.%', 1, 0, 'C', True)
        pdf.cell(20, 8, 'DDV%', 1, 0, 'C', True)
        pdf.cell(30, 8, 'Znesek', 1, 1, 'R', True)
    else:
        pdf.cell(95, 8, 'Opis storitve/izdelka', 1, 0, 'L', True)
        pdf.cell(12, 8, 'Kol.', 1, 0, 'C', True)
        pdf.cell(13, 8, 'EM', 1, 0, 'C', True)
        pdf.cell(25, 8, 'Cena/en.', 1, 0, 'R', True)
        pdf.cell(15, 8, 'Pop.%', 1, 0, 'C', True)
        pdf.cell(30, 8, 'Znesek', 1, 1, 'R', True)
    
    pdf.set_font('DejaVu', '', 9)
    for it in items:
        x = pdf.get_x()
        y = pdf.get_y()
        
        desc = it.get('opis', '')
        w_opis = 75 if is_zavezanec else 95
        pdf.multi_cell(w_opis, 6, desc, border=1)
        new_y = pdf.get_y()
        row_h = new_y - y
        
        # Zapolnimo ostala polja v isti vrstici
        pdf.set_xy(x + w_opis, y)
        pdf.cell(12, row_h, str(it.get('kolicina', 1)), 1, 0, 'C')
        pdf.cell(13, row_h, it.get('enota_mere', 'kos'), 1, 0, 'C')
        pdf.cell(25, row_h, format_money(it.get('cena_enote', 0)), 1, 0, 'R')
        pdf.cell(15, row_h, f"{it.get('popust', 0)}%", 1, 0, 'C')
        if is_zavezanec:
            pdf.cell(20, row_h, f"{it.get('stopnja_ddv', 22)}%", 1, 0, 'C')
        pdf.cell(30, row_h, format_money(it.get('znesek_skupaj', 0)), 1, 1, 'R')
        
    pdf.ln(5)
    
    # Celotni znesek (na desni)
    pdf.set_font('DejaVu', '', 10)
    if is_zavezanec:
        # ZDDV-1, čl. 82: DDV seštevek dinamično po stopnjah (ne fiksno 22%)
        # Grupiramo postavke po stopnji DDV
        ddv_skupine = {}
        for it in items:
            stopnja = float(it.get('stopnja_ddv', 22) or 22)
            kol = float(it.get('kolicina', 1) or 1)
            cena = float(it.get('cena_enote', 0) or 0)
            popust = float(it.get('popust', 0) or 0)
            neto_postavke = round(kol * cena * (1 - popust / 100), 2)
            ddv_postavke = round(neto_postavke * stopnja / 100, 2)
            if stopnja not in ddv_skupine:
                ddv_skupine[stopnja] = {'osnova': 0.0, 'ddv': 0.0}
            ddv_skupine[stopnja]['osnova'] += neto_postavke
            ddv_skupine[stopnja]['ddv'] += ddv_postavke
        skupaj_osnova = sum(g['osnova'] for g in ddv_skupine.values())
        skupaj_ddv = sum(g['ddv'] for g in ddv_skupine.values())
        pdf.cell(160, 6, 'Skupaj brez DDV:', 0, 0, 'R')
        pdf.cell(30, 6, format_money(round(skupaj_osnova, 2)), 0, 1, 'R')
        # Ena vrstica na DDV skupino (kadar je več stopenj)
        for stopnja_ddv, g in sorted(ddv_skupine.items()):
            if stopnja_ddv == 0:
                label = 'DDV (0% — oproščeno):'
            else:
                label = f'DDV ({stopnja_ddv:.4g}%):'
            pdf.cell(160, 6, label, 0, 0, 'R')
            pdf.cell(30, 6, format_money(round(g['ddv'], 2)), 0, 1, 'R')
    
    pdf.ln(2)
    pdf.set_font('DejaVu', 'B', 12)
    pdf.set_draw_color(25, 42, 86)
    pdf.set_line_width(0.5)
    pdf.cell(140, 10, 'SKUPAJ ZA PLAČILO:', 'T B', 0, 'R')
    pdf.set_text_color(200, 0, 0) # Rdeča za poudarek zneska
    pdf.cell(50, 10, format_money(invoice_data.get('znesek_skupaj', 0)), 'T B', 1, 'R')
    pdf.set_text_color(0, 0, 0)
    
    zb = invoice_data.get('zakljucno_besedilo', '')
    if zb and zb.strip():
        pdf.ln(8)
        pdf.set_font('DejaVu', 'I', 9)
        pdf.multi_cell(0, 5, zb.strip())

    noga = invoice_data.get('noga_dokumenta', '')
    if noga and noga.strip():
        pdf.ln(5)
        pdf.set_font('DejaVu', '', 8)
        pdf.set_text_color(50, 50, 50)
        pdf.multi_cell(0, 4, noga.strip())

    # Posebna opomba za ne-zavezance (če niso zavezanci za DDV)
    legal_note = "DDV ni obračunan na podlagi 1. odstavka 94. člena ZDDV-1"
    if not company_data.get('zavezanec_za_ddv', False):
        if legal_note not in zb and legal_note not in noga:
            pdf.ln(5)
            pdf.set_font('DejaVu', 'I', 8)
            pdf.set_text_color(0, 0, 0)
            pdf.cell(0, 5, legal_note, ln=1, align='L')

    # Footer
    pdf.ln(10)
    pdf.set_font('DejaVu', '', 8)
    pdf.set_text_color(100, 100, 100)
    pdf.cell(0, 4, 'Hvala za vaše zaupanje.', ln=1)
    pdf.ln(2)
    
    # Ugotovimo ali vključimo plačilne podatke in QR kodo
    # SQLite shrani bool kot 0/1, .get() pa vrne None če ključa ni (npr. stari zapisi)
    # Ugotovimo ali vključimo plačilne podatke in QR kodo
    v_placilo = True
    if 'vkljuci_placilo' in invoice_data:
        v_raw = invoice_data['vkljuci_placilo']
        # SQLite shrani 0/1, JSON pa True/False. Preverimo vse možnosti.
        if v_raw == 0 or v_raw is False or str(v_raw).lower() == '0' or str(v_raw).lower() == 'false':
            v_placilo = False
    
    odstotek = invoice_data.get('odstotek_placila', 100)
    if odstotek is None: odstotek = 100
    try: odstotek = float(odstotek)
    except: odstotek = 100
    
    if v_placilo:
        pdf.set_font('DejaVu', 'B', 8)
        pdf.set_text_color(0, 0, 0)
        pdf.cell(0, 4, 'Plačilni podatki:', ln=1)
        pdf.set_font('DejaVu', '', 8)
        pdf.cell(0, 4, f"IBAN: {company_data.get('trr', '')}", ln=1)
        pdf.cell(0, 4, f"Banka: {company_data.get('banka', '')}", ln=1)
        
        if odstotek < 100:
            znesek_delni = invoice_data.get('znesek_skupaj', 0) * (odstotek / 100)
            pdf.cell(0, 4, f"Znesek za plačilo ({odstotek}%): {format_money(znesek_delni)}", ln=1)

        # SI00 in QR koda
        raw_num = "".join(filter(str.isdigit, invoice_data.get('stevilka', '')))
        # SI00 model ne zahteva kontrolne številke
        sklic_poln = raw_num
        pdf.cell(0, 4, f"Pri plačilu uporabite referenco plačila: SI00 {sklic_poln}", ln=1)
        
        # UPN-QR generiranje (Uradni slovenski standard ZBS)
        iban = company_data.get('trr', '').replace(' ', '')
        # Upoštevamo odstotek plačila za QR kodo
        znesek_za_qr = invoice_data.get('znesek_skupaj', 0) * (odstotek / 100)
        cents = int(round(znesek_za_qr * 100))
        amount_str = f"{cents:011d}"
        
        # Podatki prejemnika (naše podjetje) - omejimo na 42 znakov
        p_name = company_data.get('naziv', '')[:42]
        p_address = company_data.get('ulica', '')[:42]
        p_city = company_data.get('posta_kraj', '')[:42]
        
        # Podatki plačnika (partner) - omejimo na 42 znakov
        c_name = partner_data.get('naziv', '')[:42]
        c_address = partner_data.get('ulica', '')[:42]
        c_city = f"{partner_data.get('postna_stevilka', '')} {partner_data.get('kraj', '')}"[:42]
        
        # Sestavimo prvih 19 polj po vrstnem redu ZBS standarda
        vsebina_qr = [
            "UPNQR",            # 1. Glava
            "",                 # 2. IBAN plačnika
            "",                 # 3. Polog
            "",                 # 4. Dvig
            "",                 # 5. Referenca plačnika
            c_name,             # 6. Ime plačnika
            c_address,          # 7. Naslov plačnika
            c_city,             # 8. Kraj plačnika
            amount_str,         # 9. Znesek
            "",                 # 10. Datum plačila
            "",                 # 11. Nujno
            "OTHR",             # 12. Koda namena
            f"Placilo racuna {invoice_data.get('stevilka', '')}"[:42], # 13. Namen
            ".".join(invoice_data.get('datum_zapadlosti', '').split('-')[::-1]) if invoice_data.get('datum_zapadlosti') else "", # 14. Rok plačila (DD.MM.YYYY)
            iban,               # 15. IBAN prejemnika
            f"SI00{sklic_poln}", # 16. Referenca prejemnika
            p_name,             # 17. Ime prejemnika
            p_address,          # 18. Naslov prejemnika
            p_city              # 19. Kraj prejemnika
        ]
        
        vsota_dolzin = sum(len(f.encode('iso-8859-2', errors='replace')) for f in vsebina_qr)
        kontrolna_vsota = vsota_dolzin + 19
        vsebina_qr.append(f"{kontrolna_vsota:03d}")
        
        qr_data_string = "\n".join(vsebina_qr)
        qr_data_bytes = qr_data_string.encode('iso-8859-2', errors='replace')
        
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=4,
        )
        qr.add_data(qr_data_bytes)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        
        fd, temp_path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        img.save(temp_path)
        
        pdf.ln(5)
        pdf.image(temp_path, x=85, w=40)
        
        try:
            os.remove(temp_path)
        except:
            pass
    
    return pdf.output()

def ustvari_in_pripni_pdf(doc_id: int):
    """
    Interna funkcija, ki generira PDF za podan dokument_id in ga shrani med priloge.
    Prepiše obstoječi PDF, če že obstaja.
    """
    try:
        conn = database.get_db()
        cursor = conn.cursor()
        
        # Pridobivanje podatkov o dokumentu
        cursor.execute("SELECT * FROM dokumenti WHERE id = ?", (doc_id,))
        doc = cursor.fetchone()
        if not doc:
            conn.close()
            return
        
        # Pridobivanje podatkov o podjetju
        cursor.execute("SELECT * FROM nastavitve LIMIT 1")
        company = cursor.fetchone()
        if not company:
            company = {}
        
        # Pridobivanje podatkov o partnerju
        cursor.execute("SELECT * FROM partnerji WHERE id = ?", (doc['partner_id'],))
        partner = cursor.fetchone()
        if not partner:
            partner = {}
            
        # Pridobivanje postavk
        cursor.execute("SELECT * FROM dokumenti_postavke WHERE dokument_id = ?", (doc_id,))
        items = [dict(i) for i in cursor.fetchall()]

        # Generiranje PDF-ja
        pdf_bytes = generate_pdf_invoice(dict(doc), dict(company), dict(partner), items)
        
        # Shranjevanje v datoteko - uporabimo predvidljivo ime za samodejni PDF
        st_safe = str(doc['stevilka']).replace('/', '-').replace('\\', '-').replace(' ', '-')
        
        doc_prefix = "Racun"
        if doc['tip'] == 'ponudbe': doc_prefix = "Ponudba"
        elif doc['tip'] == 'dobropisi': doc_prefix = "Dobropis"
        
        disk_filename = f"{doc_prefix}-{st_safe}.pdf"
        filepath = UPLOADS_DIR / disk_filename
        
        with open(filepath, "wb") as f:
            f.write(pdf_bytes)
            
        # Posodobitev tabele priloge
        # Preverimo po filename, ker je ta unikaten za naš avtomatski PDF tega dokumenta
        cursor.execute("SELECT id FROM priloge WHERE parent_type = 'dokumenti' AND parent_id = ? AND filename = ?", (doc_id, disk_filename))
        existing = cursor.fetchone()
        
        if not existing:
            original_display_name = disk_filename
            
            cursor.execute("""
                INSERT INTO priloge (parent_type, parent_id, filename, original_name)
                VALUES (?, ?, ?, ?)
            """, ('dokumenti', doc_id, disk_filename, original_display_name))
        
        conn.commit()
        conn.close()
    except Exception:
        print("KRITIČNA NAPAKA pri samodejnem generiranju PDF priloge:")
        traceback.print_exc()
        if 'conn' in locals(): conn.close()

@app.get("/api/dokumenti/pdf/{id}")
def get_pdf_invoice(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    
    # Get invoice
    cursor.execute("SELECT * FROM dokumenti WHERE id = ?", (id,))
    inv = cursor.fetchone()
    if not inv:
        conn.close()
        return {"error": "Ni najdeno"}
    
    # Get partner
    cursor.execute("SELECT * FROM partnerji WHERE id = ?", (inv['partner_id'],))
    partner = cursor.fetchone()
    if not partner:
        partner = {"naziv": "Neznan partner", "ulica": "", "posta_kraj": "", "drzava": "", "davcna_stevilka": ""}
    
    # Get items
    cursor.execute("SELECT * FROM dokumenti_postavke WHERE dokument_id = ?", (id,))
    items = [dict(r) for r in cursor.fetchall()]
    
    # Get company settings
    cursor.execute("SELECT * FROM nastavitve WHERE id = 1")
    company = cursor.fetchone()
    conn.close()
    
    pdf_content = generate_pdf_invoice(dict(inv), dict(company), dict(partner), items)
    
    
    doc_title = "Racun"
    if inv['tip'] == 'ponudbe':
        doc_title = "Ponudba"
    elif inv['tip'] == 'dobropisi':
        doc_title = "Dobropis"
        
    return Response(content=bytes(pdf_content), media_type="application/pdf", headers={
        "Content-Disposition": f"attachment; filename={doc_title}_{inv['stevilka']}.pdf"
    })

@app.post("/api/nastavitve/test_smtp")
def test_smtp(n: Nastavitve):
    if not n.smtp_server or not n.smtp_port or not n.smtp_username or not n.smtp_password:
        raise HTTPException(status_code=400, detail="Vnesite vse obvezne podatke za SMTP (strežnik, vrata, up. ime, geslo).")
    try:
        if n.smtp_use_tls:
            server = smtplib.SMTP(n.smtp_server, n.smtp_port, timeout=10)
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(n.smtp_username, n.smtp_password)
            server.quit()
        else:
            server = smtplib.SMTP_SSL(n.smtp_server, n.smtp_port, timeout=10)
            server.login(n.smtp_username, n.smtp_password)
            server.quit()
        return {"status": "success", "message": "Povezava s SMTP strežnikom je uspešna!"}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Napaka pri povezavi: {str(e)}")

@app.get("/api/email_log")
def get_email_log():
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM email_log ORDER BY poslano_at DESC LIMIT 100")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

@app.post("/api/dokumenti/send_email/{id}")
def send_email_invoice(id: int, request: EmailRequest = None):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM dokumenti WHERE id = ?", (id,))
    inv = cursor.fetchone()
    if not inv:
        conn.close()
        raise HTTPException(status_code=404, detail="Dokument ne obstaja")
    
    cursor.execute("SELECT * FROM partnerji WHERE id = ?", (inv['partner_id'],))
    partner_row = cursor.fetchone()
    partner = dict(partner_row) if partner_row else {}
    
    to_email_raw = (request.to_email if (request and request.to_email) else partner.get('email', '')) or ''
    recipients = [e.strip() for e in re.split(r'[,;\s]+', to_email_raw) if e.strip()]
    if not recipients and partner.get('email'):
        recipients = [e.strip() for e in re.split(r'[,;\s]+', partner['email']) if e.strip()]
        
    if not recipients:
        conn.close()
        raise HTTPException(status_code=400, detail="Partner nima vnesenega e-naslova in e-naslov prejemnika ni bil naveden.")
        
    to_header = ", ".join(recipients)
        
    cursor.execute("SELECT * FROM dokumenti_postavke WHERE dokument_id = ?", (id,))
    items = [dict(r) for r in cursor.fetchall()]
    
    cursor.execute("SELECT * FROM nastavitve WHERE id = 1")
    company_row = cursor.fetchone()
    conn.close()
    
    if not company_row:
        raise HTTPException(status_code=500, detail="Nastavitve niso najdene v bazi.")
    
    company = dict(company_row)
    
    if not company.get('smtp_server') or not company.get('smtp_port') or not company.get('smtp_username') or not company.get('smtp_password'):
        raise HTTPException(status_code=400, detail="SMTP nastavitve niso izpolnjene v Nastavitvah.")
        
    try:
        pdf_content = generate_pdf_invoice(dict(inv), company, partner, items)
        
        doc_title = "Racun"
        if inv['tip'] == 'ponudbe':
            doc_title = "Ponudba"
        elif inv['tip'] == 'dobropisi':
            doc_title = "Dobropis"
            
        filename = f"{doc_title}_{inv['stevilka']}.pdf"
        
        msg = MIMEMultipart()
        msg['From'] = company.get('email_posiljatelja') or company['smtp_username']
        msg['To'] = to_header
        msg['Subject'] = f"{doc_title} št. {inv['stevilka']} - {company.get('naziv', '')}"
        
        # Uporaba predloge besedila
        template = ""
        if inv['tip'] == 'izdani_racuni':
            template = company.get('email_template_racun')
        elif inv['tip'] == 'ponudbe':
            template = company.get('email_template_ponudba')
        elif inv['tip'] == 'dobropisi':
            template = company.get('email_template_dobropis')
            
        if not template:
            body = f"Spoštovani,\n\nv priponki vam pošiljamo dokument {doc_title} št. {inv['stevilka']}.\n\nLep pozdrav,\n{company.get('naziv', '')}"
        else:
            # Osnovna zamenjava placeholderjev
            body = template.replace("{stevilka}", str(inv['stevilka']))
            body = body.replace("{tip}", doc_title)
            body = body.replace("{podjetje}", company.get('naziv', ''))
            
        msg.attach(MIMEText(body, 'plain', 'utf-8'))
        
        part = MIMEApplication(pdf_content, Name=filename)
        part['Content-Disposition'] = f'attachment; filename="{filename}"'
        msg.attach(part)
        
        # Dodajanje izbranih prilog
        if request and request.priloge_ids:
            conn = database.get_db()
            cursor = conn.cursor()
            for p_id in request.priloge_ids:
                cursor.execute("SELECT * FROM priloge WHERE id = ?", (p_id,))
                p_row = cursor.fetchone()
                if p_row:
                    p_path = UPLOADS_DIR / p_row['filename']
                    if p_path.exists():
                        with open(p_path, "rb") as f:
                            p_part = MIMEApplication(f.read(), Name=p_row['original_name'])
                            p_part['Content-Disposition'] = f'attachment; filename="{p_row["original_name"]}"'
                            msg.attach(p_part)
            conn.close()
        
        if company['smtp_use_tls']:
            server = smtplib.SMTP(company['smtp_server'], int(company['smtp_port']), timeout=10)
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(company['smtp_username'], company['smtp_password'])
            server.send_message(msg, to_addrs=recipients)
            server.quit()
        else:
            server = smtplib.SMTP_SSL(company['smtp_server'], int(company['smtp_port']), timeout=10)
            server.login(company['smtp_username'], company['smtp_password'])
            server.send_message(msg, to_addrs=recipients)
            server.quit()
            
        # Logiranje uspešnega pošiljanja
        conn = database.get_db()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO email_log (dokument_id, tip_dokumenta, stevilka_dokumenta, prejemnik, zadeva, status, poslano_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (id, inv['tip'], inv['stevilka'], to_header, msg['Subject'], 'success', get_now_slo()))
        conn.commit()
        conn.close()
            
        return {"status": "success", "message": "E-pošta je bila uspešno poslana."}
    except Exception as e:
        # Logiranje napake
        try:
            conn = database.get_db()
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO email_log (dokument_id, tip_dokumenta, stevilka_dokumenta, prejemnik, zadeva, status, napaka, poslano_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (id, inv['tip'], inv['stevilka'], to_header if 'to_header' in locals() else partner.get('email', ''), f"{doc_title} št. {inv['stevilka']}", 'error', str(e), get_now_slo()))
            conn.commit()
            conn.close()
        except: pass
        raise HTTPException(status_code=500, detail=f"Napaka pri pošiljanju: {str(e)}")

@app.post("/api/dokumenti/send_reminder/{id}")
def send_reminder_invoice(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM dokumenti WHERE id = ?", (id,))
    inv = cursor.fetchone()
    if not inv:
        conn.close()
        raise HTTPException(status_code=404, detail="Dokument ne obstaja")
    
    cursor.execute("SELECT * FROM partnerji WHERE id = ?", (inv['partner_id'],))
    partner_row = cursor.fetchone()
    if not partner_row or not partner_row['email']:
        conn.close()
        raise HTTPException(status_code=400, detail="Partner nima vnesenega e-naslova.")
        
    cursor.execute("SELECT * FROM dokumenti_postavke WHERE dokument_id = ?", (id,))
    items = [dict(r) for r in cursor.fetchall()]
    
    cursor.execute("SELECT * FROM nastavitve WHERE id = 1")
    company_row = cursor.fetchone()
    conn.close()
    
    if not company_row:
        raise HTTPException(status_code=500, detail="Nastavitve niso najdene v bazi.")
    
    company = dict(company_row)
    partner = dict(partner_row)
    
    if not company.get('smtp_server') or not company.get('smtp_port') or not company.get('smtp_username') or not company.get('smtp_password'):
        raise HTTPException(status_code=400, detail="SMTP nastavitve niso izpolnjene v Nastavitvah.")
        
    try:
        pdf_content = generate_pdf_invoice(dict(inv), company, partner, items)
        
        doc_title = "Opomin za racun"
        filename = f"Opomin_{inv['stevilka']}.pdf"
        
        msg = MIMEMultipart()
        msg['From'] = company.get('email_posiljatelja') or company['smtp_username']
        msg['To'] = partner['email']
        msg['Subject'] = f"Opomin za račun št. {inv['stevilka']} - {company.get('naziv', '')}"
        
        # Format due date for placeholders
        zapadlost_str = inv['datum_zapadlosti'] or ""
        if zapadlost_str:
            try:
                from datetime import datetime
                dt = datetime.strptime(zapadlost_str, "%Y-%m-%d")
                zapadlost_str = dt.strftime("%d.%m.%Y")
            except Exception:
                pass
                
        znesek_str = f"{inv['znesek_skupaj']:.2f}"
        
        # Uporaba predloge besedila za opomine
        template = company.get('email_template_opomin')
            
        if not template:
            body = (
                f"Spoštovani,\n\n"
                f"ugotavljamo, da račun št. {inv['stevilka']} z zapadlostjo {zapadlost_str} še ni poravnan. "
                f"Prosimo vas, da znesek {znesek_str} € čim prej nakažete na naš TRR.\n\n"
                f"Če ste račun medtem že plačali, se vam zahvaljujemo in ta opomin štejte za brezpredmeten.\n\n"
                f"Lep pozdrav,\n{company.get('naziv', '')}"
            )
        else:
            # Osnovna zamenjava placeholderjev
            body = template.replace("{stevilka}", str(inv['stevilka']))
            body = body.replace("{tip}", doc_title)
            body = body.replace("{podjetje}", company.get('naziv', ''))
            body = body.replace("{zapadlost}", zapadlost_str)
            body = body.replace("{znesek}", znesek_str)
            
        msg.attach(MIMEText(body, 'plain', 'utf-8'))
        
        part = MIMEApplication(pdf_content, Name=filename)
        part['Content-Disposition'] = f'attachment; filename="{filename}"'
        msg.attach(part)
        
        if company['smtp_use_tls']:
            server = smtplib.SMTP(company['smtp_server'], int(company['smtp_port']), timeout=10)
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(company['smtp_username'], company['smtp_password'])
            server.send_message(msg)
            server.quit()
        else:
            server = smtplib.SMTP_SSL(company['smtp_server'], int(company['smtp_port']), timeout=10)
            server.login(company['smtp_username'], company['smtp_password'])
            server.send_message(msg)
            server.quit()
            
        # Logiranje uspešnega pošiljanja
        conn = database.get_db()
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO email_log (dokument_id, tip_dokumenta, stevilka_dokumenta, prejemnik, zadeva, status, poslano_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (id, 'opomin', inv['stevilka'], partner['email'], msg['Subject'], 'success', get_now_slo()))
        conn.commit()
        conn.close()
            
        return {"status": "success", "message": "Opomin je bil uspešno poslan."}
    except Exception as e:
        # Logiranje napake
        try:
            conn = database.get_db()
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO email_log (dokument_id, tip_dokumenta, stevilka_dokumenta, prejemnik, zadeva, status, napaka, poslano_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (id, 'opomin', inv['stevilka'], partner['email'], f"Opomin št. {inv['stevilka']}", 'error', str(e), get_now_slo()))
            conn.commit()
            conn.close()
        except: pass
        raise HTTPException(status_code=500, detail=f"Napaka pri pošiljanju opomina: {str(e)}")

def parse_eslog_xml(xml_data):
    """
    Parsira e-SLOG XML na način, ki ignorira namespace (Namespace-Agnostic).
    Podpira UBL, e-Slog 1.6 in EDI-XML (Telemach).
    """
    if xml_data.startswith(b'\xef\xbb\xbf'):
        xml_data = xml_data[3:]
        
    root = ET.fromstring(xml_data)
    
    # 0. Ugotovimo tip dokumenta (380 = Racun, 381 = Dobropis)
    doc_type_code = "380"
    for el in root.iter():
        tag = el.tag.split('}')[-1]
        if tag == 'InvoiceTypeCode' or tag == 'D_1001':
            if el.text:
                doc_type_code = el.text.strip()
                break
    
    tip = 'prejeti_dobropisi' if doc_type_code == '381' else 'prejeti_racuni'

    def get_tag(el):

        return el.tag.split('}')[-1]

    def find_all(tag_name, root_el=root):
        """Poišče vse elemente z določenim imenom taga, ne glede na namespace."""
        res = []
        for el in root_el.iter():
            if get_tag(el) == tag_name:
                res.append(el)
        return res

    def find_one(tag_name, root_el=root):
        """Poišče prvi element z določenim imenom taga."""
        for el in root_el.iter():
            if get_tag(el) == tag_name:
                return el
        return None

    def find_path_val(path_list, root_el=root):
        """Preišče več možnih imen tagov in vrne vrednost prvega najdenega."""
        for name in path_list:
            el = find_one(name, root_el)
            if el is not None and el.text:
                return el.text.strip()
        return ""

    def find_edi_val(segment_tag, qual_tag, qual_val, value_tag, root_el=root):
        """Poišče EDIFACT segment (npr. S_DTM), preveri kvalifikator in vrne vrednost."""
        segments = find_all(segment_tag, root_el)
        for seg in segments:
            q_el = find_one(qual_tag, seg)
            if q_el is not None and q_el.text == qual_val:
                v_el = find_one(value_tag, seg)
                if v_el is not None and v_el.text:
                    return v_el.text.strip()
        return ""

    def find_child_val(tag_name, root_el=root):
        """Poišče neposrednega otroka z določenim imenom taga."""
        for el in root_el:
            if get_tag(el) == tag_name:
                return el.text.strip() if el.text else ""
        return None

    # 1. Številka računa
    stevilka = find_edi_val('S_BGM', 'D_1001', doc_type_code, 'D_1004')

    if not stevilka:
        # Bolj robusten fallback za EDIFACT (poišči D_1004 v kateremkoli S_BGM)
        for bgm in find_all('S_BGM'):
            v = find_one('D_1004', bgm)
            if v is not None and v.text:
                stevilka = v.text.strip()
                break
    if not stevilka:
        for name in ['ID', 'ŠtevilkaRačuna', 'StevilkaRacuna', 'IdRačuna', 'InvoiceNumber', 'DocumentNumber']:
            val = find_child_val(name, root)
            if val:
                stevilka = val
                break
    # 2. Datumi
    datum_izdaje = find_edi_val('S_DTM', 'D_2005', '137', 'D_2380') or find_path_val(['IssueDate', 'DatumRačuna', 'DatumRacuna', 'DatumIzdaje', 'Datum'])
    if datum_izdaje and 'T' in datum_izdaje: datum_izdaje = datum_izdaje.split('T')[0]
    
    datum_zapadlosti = find_edi_val('S_DTM', 'D_2005', '13', 'D_2380') or find_edi_val('S_DTM', 'D_2005', '209', 'D_2380') or find_edi_val('S_DTM', 'D_2005', '35', 'D_2380')
    if not datum_zapadlosti:
        datum_zapadlosti = find_path_val(['DueDate', 'DatumValute', 'DatumZapadlosti'])
    if datum_zapadlosti and 'T' in datum_zapadlosti: datum_zapadlosti = datum_zapadlosti.split('T')[0]

    ds_od = find_edi_val('S_DTM', 'D_2005', '167', 'D_2380')
    ds_do = find_edi_val('S_DTM', 'D_2005', '168', 'D_2380')
    datum_storitve = find_path_val(['DatumOpravljeneStoritve', 'DatumStoritve', 'DatumDobave'])
    if not datum_storitve: datum_storitve = ds_do or datum_izdaje

    # 3. Partner (Dobavitelj)
    seller_naziv = ""
    seller_davcna = ""
    seller_ulica = ""
    seller_postna = ""
    seller_kraj = ""
    seller_trr = ""
    seller_telefon = ""
    seller_email = ""
    
    # Iščemo NAD segment s SE (Seller)
    g_sg2_nodes = find_all('G_SG2')
    for g2 in g_sg2_nodes:
        nad = find_one('S_NAD', g2)
        if nad is not None:
            q = find_one('D_3035', nad)
            if q is not None and q.text in ['SE', 'II', 'SU', 'PR']:
                v_naziv = find_one('D_3036', nad)
                if v_naziv is not None: seller_naziv = v_naziv.text.strip()
                
                # Ulica, Kraj, Pošta v EDIFACT
                v_ulica = find_one('D_3042', nad)
                if v_ulica is not None: seller_ulica = v_ulica.text.strip()
                v_kraj = find_one('D_3164', nad)
                if v_kraj is not None: seller_kraj = v_kraj.text.strip()
                v_postna = find_one('D_3251', nad)
                if v_postna is not None: seller_postna = v_postna.text.strip()
                
                # Davčna je v G2 nivoju (navadno v G_SG3/S_RFF)
                seller_davcna = find_edi_val('S_RFF', 'D_1153', 'VA', 'D_1154', g2) or find_edi_val('S_RFF', 'D_1153', 'AHP', 'D_1154', g2) or find_edi_val('S_RFF', 'D_1153', 'CR', 'D_1154', g2)
                
                # Telefon in Email (S_COM)
                seller_email = find_edi_val('S_COM', 'D_3155', 'EM', 'D_3148', g2)
                seller_telefon = find_edi_val('S_COM', 'D_3155', 'TE', 'D_3148', g2)
                
                # IBAN (S_FII)
                fii = find_one('S_FII', g2)
                if fii is not None:
                    v_iban = find_one('D_3194', fii)
                    if v_iban is not None: seller_trr = v_iban.text.strip()
                break
            
    # Iskanje končano. Če davčne nismo našli znotraj SE vozlišča, ne smemo
    # iskati globalno, ker bi lahko dobili davčno od kupca (uporabnika).
        
    if not seller_davcna or not seller_naziv:
        # Fallback na standardne UBL/1.6 nivoje
        seller_node = find_one('AccountingSupplierParty') or find_one('Izdajatelj') or find_one('Prodajalec')
        if seller_node is not None:
            seller_naziv = seller_naziv or find_path_val(['Name', 'RegistrationName', 'Naziv', 'PartyName/Name'], seller_node)
            seller_davcna = seller_davcna or find_path_val(['CompanyID', 'DavčnaŠtevilka', 'DavcnaStevilka', 'PartyTaxScheme/CompanyID'], seller_node)
            seller_ulica = seller_ulica or find_path_val(['PostalAddress/StreetName', 'Naslov'], seller_node)
            seller_postna = seller_postna or find_path_val(['PostalAddress/PostalZone', 'PoštnaŠtevilka'], seller_node)
            seller_kraj = seller_kraj or find_path_val(['PostalAddress/CityName', 'Kraj'], seller_node)
            seller_trr = seller_trr or find_path_val(['FinancialAccount/ID'], seller_node)
            seller_email = seller_email or find_path_val(['Contact/ElectronicMail', 'Email'], seller_node)
            seller_telefon = seller_telefon or find_path_val(['Contact/Telephone', 'Telefon'], seller_node)

    # VAT Payee detection
    is_zavezanec = seller_davcna and ('SI' in seller_davcna.upper())
    seller_davcna_cisto = re.sub(r'[^0-9]', '', seller_davcna).strip() if seller_davcna else ""

    # 4. Zneski (ostaja isto)
    # ...
    z_skupaj_s = find_edi_val('S_MOA', 'D_5025', '9', 'D_5004') or find_path_val(['PayableAmount', 'ZnesekZaPlačilo', 'ZnesekSkupaj'])
    znesek_skupaj = float((z_skupaj_s or "0").replace(',', '.'))
    
    z_neto_s = find_edi_val('S_MOA', 'D_5025', '79', 'D_5004') or find_path_val(['TaxExclusiveAmount', 'ZnesekBrezDDV', 'NetoZnesek'])
    znesek_brez_ddv = float((z_neto_s or "0").replace(',', '.'))
    
    znesek_ddv = znesek_skupaj - znesek_brez_ddv

        # 5. Postavke
    postavke = []
    lines = find_all('G_SG26') or find_all('InvoiceLine') or find_all('Postavka')
    
    for line in lines:
        opis = find_path_val(['D_7008', 'Name', 'Opis', 'NazivArtikla'], line)
        if not opis: continue
        
        kol_s = find_path_val(['D_6060', 'InvoicedQuantity', 'Količina', 'Kolicina'], line)
        kolicina = float((kol_s or "1").replace(',', '.'))
        
        # Stopnja DDV (Percent v UBL, D_5278 v EDIFACT)
        ddv_s = find_path_val(['Percent', 'D_5278'], line)
        ddv_rate = float((ddv_s or "22.0").replace(',', '.'))
        
        # Neto znesek postavke
        skupaj_l_neto_s = find_edi_val('S_MOA', 'D_5025', '203', 'D_5004', line) or find_path_val(['LineExtensionAmount', 'ZnesekPostavke', 'Znesek'], line)
        skupaj_l_neto = float((skupaj_l_neto_s or "0").replace(',', '.'))
        
        # Znesek skupaj (bruto, z DDV)
        skupaj_l_bruto = skupaj_l_neto * (1 + ddv_rate / 100)

        # Cena na enoto: vedno izračunamo iz skupaj / kolicina za konsistentnost
        # (PriceAmount v XML se ne ujema vedno s formulo kolicina × cena)
        if kolicina != 0:
            cena_enote = skupaj_l_bruto / kolicina
        else:
            # Fallback na PriceAmount iz XML
            cena_s = find_path_val(['D_5118', 'PriceAmount', 'Cena'], line)
            cena_neto = float((cena_s or "0").replace(',', '.'))
            cena_enote = cena_neto * (1 + ddv_rate / 100) if cena_neto > 0 else skupaj_l_bruto

        postavke.append({
            "opis": opis,
            "kolicina": kolicina,
            "cena_enote": round(cena_enote, 6),
            "znesek_skupaj": round(skupaj_l_bruto, 2),
            "stopnja_ddv": ddv_rate
        })

    return {
        "stevilka": stevilka or "NEZNANA",
        "datum_izdaje": datum_izdaje or "2026-01-01",
        "datum_zapadlosti": datum_zapadlosti or datum_izdaje,
        "datum_storitve": datum_storitve or datum_izdaje,
        "datum_storitve_od": ds_od or datum_izdaje,
        "datum_storitve_do": ds_do or datum_izdaje,
        "partner": {
            "naziv": seller_naziv or "Neznan dobavitelj",
            "davcna_stevilka": seller_davcna_cisto,
            "ulica": seller_ulica or "",
            "postna_stevilka": seller_postna or "",
            "kraj": seller_kraj or "",
            "drzava": "Slovenija",
            "trr": seller_trr or "",
            "telefon": seller_telefon or "",
            "email": seller_email or "",
            "zavezanec_za_ddv": is_zavezanec
        },
        "znesek_skupaj": znesek_skupaj,
        "znesek_brez_ddv": znesek_brez_ddv,
        "znesek_ddv": znesek_ddv,
        "postavke": postavke,
        "tip": tip
    }


@app.post("/api/dokumenti/import_eslog_pregled")
async def import_eslog_pregled(file: UploadFile = File(...)):
    try:
        content = await file.read()
        results = []
        
        if file.filename.endswith('.zip'):
            with zipfile.ZipFile(io.BytesIO(content)) as z:
                for name in z.namelist():
                    if name.lower().endswith('.xml'):
                        xml_content = z.read(name)
                        try:
                            parsed = parse_eslog_xml(xml_content)
                            enriched = _enrich_eslog_data(parsed)
                            results.append(enriched)
                        except Exception as e:
                            print(f"Error parsing {name}: {e}")
                    elif name.lower().endswith('.png') or name.lower().endswith('.pdf'):
                        # AliExpress ali Temu?
                        f_content = z.read(name)
                        try:
                            parsed = None
                            if name.lower().endswith('.png'):
                                parsed = extract_aliexpress_png(f_content)
                            else:
                                parsed = invoice_ocr.process_invoice_data(f_content, name)
                            
                            if parsed:
                                enriched = _enrich_eslog_data(parsed)
                                enriched['file_data'] = base64.b64encode(f_content).decode('utf-8')
                                enriched['file_name'] = name
                                results.append(enriched)
                        except Exception as e:
                            print(f"Error parsing {name}: {e}")
        else:
            if file.filename.lower().endswith('.xml'):
                parsed = parse_eslog_xml(content)
                enriched = _enrich_eslog_data(parsed)
                results.append(enriched)
            elif file.filename.lower().endswith(('.png', '.jpg', '.jpeg')):
                # Najprej poskusi z Llama AI (ki se uči iz primerov)
                parsed = invoice_ocr.process_invoice_data(content, file.filename)
                # Fallback: če Llama ni na voljo, uporabi regex parser za AliExpress
                if not parsed:
                    parsed = extract_aliexpress_png(content)
                
                if parsed:
                    enriched = _enrich_eslog_data(parsed)
                    enriched['file_data'] = base64.b64encode(content).decode('utf-8')
                    enriched['file_name'] = file.filename
                    results.append(enriched)
            elif file.filename.lower().endswith('.pdf'):
                parsed = invoice_ocr.process_invoice_data(content, file.filename)
                
                if parsed:
                    enriched = _enrich_eslog_data(parsed)
                    enriched['file_data'] = base64.b64encode(content).decode('utf-8')
                    enriched['file_name'] = file.filename
                    results.append(enriched)

        return {"items": results, "count": len(results)}
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

def _enrich_eslog_data(data):
    # Preveri če partner obstaja
    davcna = (data['partner'].get('davcna_stevilka') or "").strip()
    naziv = (data['partner'].get('naziv') or "").strip()
    
    # Čiščenje davčne številke in TRR preprečevanje zamenjave (IBAN v davčni številki)
    if davcna:
        # Preveri, če je davčna številka dejansko IBAN (npr. začne se z SI56 ali je predolga)
        davcna_clean = re.sub(r'\s+', '', davcna).upper()
        if len(davcna_clean) > 12 or davcna_clean.startswith('SI56') or re.match(r'^[A-Z]{2}\d{2}[A-Z0-9]{10,}', davcna_clean):
            # To je IBAN! Premakni v TRR in sprazni davčno številko
            data['partner']['trr'] = davcna
            data['partner']['davcna_stevilka'] = ""
            davcna = ""
            
    conn = database.get_db()
    cursor = conn.cursor()
    row = None
    
    if davcna:
        # 1. Poskusi ujemanje po davčni številki (samo če ni prazna, z ali brez SI predpone)
        d_clean = re.sub(r'[^0-9]', '', davcna)
        cursor.execute("""
            SELECT id, naziv, davcna_stevilka, ulica, postna_stevilka, kraj, drzava, trr, telefon, email 
            FROM partnerji 
            WHERE davcna_stevilka = ? OR davcna_stevilka = ? OR davcna_stevilka = ? OR davcna_stevilka = ?
        """, (davcna, d_clean, f"SI{d_clean}", f"SI {d_clean}"))
        row = cursor.fetchone()
    
    if not row and naziv:
        # 2. Poskusi ujemanje po točnem nazivu
        cursor.execute("SELECT id, naziv, davcna_stevilka, ulica, postna_stevilka, kraj, drzava, trr, telefon, email FROM partnerji WHERE UPPER(naziv) = UPPER(?)", (naziv,))
        row = cursor.fetchone()
        
    if not row and naziv:
        # 3. Poskusi "po korenu" — vzemi prvi del naziva (brez d.o.o., s.p. itd)
        # Odstranimo vse do vejice ali pike ali d.o.o.
        koren = re.split(r'[,.\s]+(?:d\.?\s*o\.?\s*o\.?|s\.?\s*p\.?|d\.?\s*d\.?)\b', naziv, flags=re.IGNORECASE)[0].strip()
        if len(koren) > 3:
            cursor.execute("SELECT id, naziv, davcna_stevilka, ulica, postna_stevilka, kraj, drzava, trr, telefon, email FROM partnerji WHERE UPPER(naziv) LIKE UPPER(?)", (f"%{koren}%",))
            row = cursor.fetchone()
        
    if not row and naziv:
        # 3. Posebna pravila za tuje platforme
        if naziv.lower() == 'aliexpress':
            cursor.execute("SELECT id, naziv, davcna_stevilka, ulica, postna_stevilka, kraj, drzava, trr, telefon, email FROM partnerji WHERE UPPER(naziv) LIKE '%ALIBABA%' OR UPPER(naziv) = 'ALIEXPRESS'")
            row = cursor.fetchone()
        elif naziv.lower() == 'temu':
            cursor.execute("SELECT id, naziv, davcna_stevilka, ulica, postna_stevilka, kraj, drzava, trr, telefon, email FROM partnerji WHERE UPPER(naziv) LIKE '%WHALECO%' OR UPPER(naziv) = 'TEMU'")
            row = cursor.fetchone()

    conn.close()
    
    data['partner_obstaja'] = row is not None
    data['bizi_enriched'] = False

    if row:
        data['partner']['id'] = row['id']
        data['partner']['naziv'] = row['naziv']
        data['partner']['davcna_stevilka'] = row['davcna_stevilka']
        data['partner']['ulica'] = row['ulica']
        data['partner']['postna_stevilka'] = row['postna_stevilka']
        data['partner']['kraj'] = row['kraj']
        data['partner']['drzava'] = row['drzava']
        data['partner']['trr'] = row['trr']
        data['partner']['telefon'] = row['telefon']
        data['partner']['email'] = row['email']
    else:
        # Novi partner
        drzava = data['partner'].get('drzava', 'Slovenija')
        
        # Enforce that if tax ID has typical Slovenian markers, it is Slovenia
        davcna = (data['partner'].get('davcna_stevilka') or "").strip()
        if davcna.startswith('SI') or (davcna.isdigit() and len(davcna) == 8):
            drzava = 'Slovenija'
            data['partner']['drzava'] = 'Slovenija'
            
        if drzava == 'Slovenija':
            # Novi slovenski partner — obogatimo podatke z Bizi.si
            naziv_za_iskanje = data['partner'].get('naziv', '')
            if naziv_za_iskanje:
                try:
                    bizi_results = search_bizi(naziv_za_iskanje)
                    if bizi_results:
                        best = bizi_results[0]
                        posta_kraj_split = best.get('posta_kraj', '').split(' ', 1)
                        postna = posta_kraj_split[0] if len(posta_kraj_split) > 0 else ''
                        kraj = posta_kraj_split[1] if len(posta_kraj_split) > 1 else ''
                        
                        detail = bizi_detail(best['link'])
                        data['partner']['naziv'] = best['naziv'] or data['partner']['naziv']
                        data['partner']['ulica'] = best.get('naslov') or data['partner'].get('ulica', '')
                        data['partner']['postna_stevilka'] = postna or data['partner'].get('postna_stevilka', '')
                        data['partner']['kraj'] = kraj or data['partner'].get('kraj', '')
                        data['partner']['telefon'] = detail.get('telefon') or data['partner'].get('telefon', '')
                        data['partner']['email'] = detail.get('email') or data['partner'].get('email', '')
                        
                        # Preveri, če Bizi vrne IBAN v polju davčne ali TRR
                        bizi_trr = detail.get('trr') or data['partner'].get('trr', '')
                        bizi_davcna = detail.get('davcna_stevilka') or best.get('davcna_stevilka') or ''
                        
                        # Čiščenje bizi rezultatov
                        if bizi_davcna:
                            bizi_davcna_clean = re.sub(r'\s+', '', bizi_davcna).upper()
                            if bizi_davcna_clean.startswith('SI56') or len(bizi_davcna_clean) > 12:
                                bizi_trr = bizi_davcna
                                bizi_davcna = ""
                                
                        data['partner']['trr'] = bizi_trr
                        if bizi_davcna:
                            data['partner']['davcna_stevilka'] = bizi_davcna
                        data['partner']['zavezanec_za_ddv'] = detail.get('zavezanec_za_ddv', best.get('zavezanec_za_ddv', False))
                        data['bizi_enriched'] = True
                except Exception as bizi_err:
                    print(f"Bizi.si enrichment failed: {bizi_err}")
                    
    # Za Google in AliExpress nastavimo, da je račun plačan s poslovno kartico in brez sklica
    p_naziv_low = (data.get('partner', {}).get('naziv') or '').lower()
    if 'google' in p_naziv_low or 'aliexpress' in p_naziv_low:
        data['sklic'] = ''
        data['placano'] = True
        data['placan'] = True
        data['nacin_placila'] = 'Poslovna kartica'
        
    return data

@app.post("/api/dokumenti/import_eslog_bulk_potrdi")
async def import_eslog_bulk_potrdi(request_data: dict):
    items = request_data.get("items", [])
    results = []
    for data in items:
        try:
            doc_id = await _save_imported_eslog(data)
            results.append(doc_id)
        except Exception as e:
            print(f"Bulk save error: {e}")
    return {"status": "success", "count": len(results), "ids": results}

async def _save_imported_eslog(data):
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        # 1. Partner — mora obstajati v bazi; samodejno ustvarjanje ni dovoljeno
        partner_id = data['partner'].get('id')
        if not partner_id:
            # Zadnja obramba: preverimo po davčni ali nazivu
            p = data['partner']
            davcna = (p.get('davcna_stevilka') or '').strip()
            naziv = (p.get('naziv') or '').strip()
            if davcna:
                d_clean = re.sub(r'[^0-9]', '', davcna)
                cursor.execute("""
                    SELECT id FROM partnerji 
                    WHERE davcna_stevilka = ? OR davcna_stevilka = ? OR davcna_stevilka = ? OR davcna_stevilka = ?
                """, (davcna, d_clean, f"SI{d_clean}", f"SI {d_clean}"))
                row = cursor.fetchone()
                if row:
                    partner_id = row['id']
            if not partner_id and naziv:
                cursor.execute("SELECT id FROM partnerji WHERE UPPER(naziv) = UPPER(?)", (naziv,))
                row = cursor.fetchone()
                if row:
                    partner_id = row['id']
            if not partner_id:
                raise ValueError(f"Partner '{naziv or davcna or 'neznano'}' ni v bazi. Dodajte ga najprej prek gumba '+ Nov partner'.")
        
        # 2. Dokument
        poslovno_leto = int(data['datum_izdaje'].split('-')[0]) if '-' in data['datum_izdaje'] else 2026
        status = 'neplačano'
        datum_placila = None
        nacin_placila = None
        
        if data.get('placan') or data.get('placano'):
            status = 'plačano'
            datum_placila = data.get('datum_placila') or data['datum_izdaje']
            nacin_placila = data.get('nacin_placila') or 'Poslovna kartica'

        doc_tip = data.get('tip', 'prejeti_racuni')

        # Generiranje interne stevilke
        cursor.execute("SELECT interna_stevilka FROM dokumenti WHERE tip = ? AND poslovno_leto = ? AND interna_stevilka LIKE '%-%'", (doc_tip, poslovno_leto))
        rows = cursor.fetchall()
        max_int = 0
        for r in rows:
            st = r['interna_stevilka']
            if not st: continue
            try:
                parts = st.split('-')
                if len(parts) == 2:
                    num = int(parts[0]) if parts[0].isdigit() and int(parts[0]) != poslovno_leto else int(parts[1])
                    if num > max_int: max_int = num
            except: pass
        next_int = max_int + 1
        interna_st = f"{next_int:03d}-{poslovno_leto}"

        cursor.execute("""
            INSERT INTO dokumenti (poslovno_leto, tip, stevilka, interna_stevilka, partner_id, datum_izdaje, datum_zapadlosti, 
                                   datum_storitve_od, datum_storitve_do, znesek_brez_ddv, znesek_ddv, 
                                   znesek_skupaj, valuta, tecaj, znesek_v_valuti, status, datum_placila, nacin_placila, sklic)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (poslovno_leto, doc_tip, data['stevilka'], interna_st, partner_id, data['datum_izdaje'], data['datum_zapadlosti'], 
              data['datum_storitve_od'], data['datum_storitve_do'], data['znesek_brez_ddv'], 
              data['znesek_ddv'], data['znesek_skupaj'], data.get('valuta', 'EUR'), 
              data.get('tecaj', 1.0), data.get('znesek_v_valuti', data['znesek_skupaj']),
              status, datum_placila, nacin_placila, data.get('sklic', '')))
        
        doc_id = cursor.lastrowid

        # 3. Priloga (v isti transakciji!)
        if 'file_data' in data and 'file_name' in data:
            file_content = base64.b64decode(data['file_data'])
            ext = Path(data['file_name']).suffix.lower()
            unique_name = f"{uuid.uuid4().hex}{ext}"
            dest = UPLOADS_DIR / unique_name
            with open(dest, "wb") as f:
                f.write(file_content)
            
            cursor.execute(
                "INSERT INTO priloge (parent_type, parent_id, filename, original_name, uploaded_at) VALUES (?, ?, ?, ?, ?)",
                ('dokumenti', doc_id, unique_name, data['file_name'], get_now_slo())
            )
        
        # 4. Postavke
        for it in data['postavke']:
            cursor.execute("""
                INSERT INTO dokumenti_postavke (dokument_id, artikel_id, opis, kolicina, cena_enote, popust, stopnja_ddv, znesek_skupaj, konto, enota_mere)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (doc_id, it.get('artikel_id'), it['opis'], it['kolicina'], it['cena_enote'], it.get('popust', 0), it['stopnja_ddv'], it['znesek_skupaj'], it.get('konto'), it.get('enota_mere', 'kos')))
        
        conn.commit()
        return doc_id
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()

@app.post("/api/dokumenti/import_eslog_potrdi")
async def import_eslog_potrdi(data: dict):
    try:
        # Preveri, če je način učenja aktiven
        conn = database.get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT vrednost FROM llama_settings WHERE kljuc = 'learning_mode'")
        row = cursor.fetchone()
        conn.close()
        learning_active = (row['vrednost'] == '1') if row else False
        
        ocr_text = data.pop("ocr_text", None)
        original_data = data.pop("original_data", None)
        
        doc_id = await _save_imported_eslog(data)
        
        # Shrani primer učenja, če je način učenja aktiven in je prisotno OCR besedilo
        if learning_active and ocr_text:
            try:
                invoice_ocr.save_llama_learning_example(ocr_text, data, original_data, data.get("file_name", ""))
            except Exception as ex_err:
                print(f"Napaka pri shranjevanju llama učenja: {ex_err}")
                
        return {"status": "success", "id": doc_id}
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

class ZakljucnoBesedilo(BaseModel):
    id: Optional[int] = None
    naziv: str
    besedilo: str

@app.get("/api/zakljucna_besedila")
def get_zakljucna_besedila():
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM zakljucna_besedila")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

@app.post("/api/zakljucna_besedila")
def create_zakljucno_besedilo(zb: ZakljucnoBesedilo):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO zakljucna_besedila (naziv, besedilo) VALUES (?, ?)", (zb.naziv, zb.besedilo))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.put("/api/zakljucna_besedila/{id}")
def update_zakljucno_besedilo(id: int, zb: ZakljucnoBesedilo):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE zakljucna_besedila SET naziv=?, besedilo=? WHERE id = ?", (zb.naziv, zb.besedilo, id))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.delete("/api/zakljucna_besedila/{id}")
def delete_zakljucno_besedilo(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM zakljucna_besedila WHERE id = ?", (id,))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.get("/api/tecaj")
def get_tecaj(valuta: str, datum: Optional[str] = "latest"):
    try:
        # Frankfurter API včasih zavrača klice iz brskalnika (CORS), zato to naredimo na strežniku
        url = f"https://api.frankfurter.app/{datum}?from={valuta}&to=EUR"
        response = requests.get(url, timeout=5)
        
        if response.status_code != 200 and datum != "latest":
            # Poskusimo z 'latest' če datum ne obstaja
            response = requests.get(f"https://api.frankfurter.app/latest?from={valuta}&to=EUR", timeout=5)
            
        if response.status_code == 200:
            return response.json()
        else:
            return {"rates": {"EUR": 1.0}, "error": "API response error"}
    except Exception as e:
        return {"rates": {"EUR": 1.0}, "error": str(e)}

def _add_attachment(parent_type, parent_id, filename, content):
    ext = Path(filename).suffix.lower()
    unique_name = f"{uuid.uuid4().hex}{ext}"
    dest = UPLOADS_DIR / unique_name
    
    with open(dest, "wb") as f:
        f.write(content)
    
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO priloge (parent_type, parent_id, filename, original_name, uploaded_at) VALUES (?, ?, ?, ?, ?)",
        (parent_type, parent_id, unique_name, filename, get_now_slo())
    )
    conn.commit()
    conn.close()

def extract_aliexpress_png(content):
    """Izboljšan parser za AliExpress PNG račune.
    - Prebere posamezne artikle iz 'Item detail' sekcije
    - Loči Shipping fee kot ločeno postavko
    - Pravilno izračuna cene brez DDV (ker je VAT vključen)
    - Nastavi status Plačano + Poslovna kartica (plačilo z Visa kartico)
    """
    try:
        img = Image.open(io.BytesIO(content))
        # Izboljšava slike za OCR: povečanje kontrasta + grayscale
        img = img.convert('L')
        ocr_text = pytesseract.image_to_string(img, lang='eng')
    except Exception as e:
        print(f"OCR Error: {e}")
        ocr_text = ""

    print(f"[AliExpress OCR] Prebrano besedilo:\n{ocr_text[:500]}")

    m_map = {'Jan':'01','Feb':'02','Mar':'03','Apr':'04','May':'05','Jun':'06','Jul':'07','Aug':'08','Sep':'09','Oct':'10','Nov':'11','Dec':'12'}
    order_date = datetime.now().strftime("%Y-%m-%d")
    
    pats = [
        r'(?:Order time|Paid on|Date)[^\w]*([A-Za-z]{3})\s+(\d{1,2})[,\.\s]+(\d{4})',
        r'([A-Za-z]{3})\s+(\d{1,2})[,\.\s]+(\d{4})',
        r'(\d{1,2})\s+([A-Za-z]{3})[,\.\s]+(\d{4})',
        r'([A-Za-z]{3,10})\s+(\d{1,2})[,\.\s]+(\d{4})',
        r'(\d{4})-(\d{2})-(\d{2})'
    ]
    for pat in pats:
        m = re.search(pat, ocr_text, re.IGNORECASE)
        if m:
            try:
                g = m.groups()
                if '([A-Za-z]' in pat:
                    mm, d, y = g[0][:3].capitalize(), g[1].zfill(2), g[2]
                    if mm in m_map: order_date = f"{y}-{m_map[mm]}-{d}"
                elif '(\\d{1,2})\\s+([A-Za-z]' in pat:
                    d, mm, y = g[0].zfill(2), g[1][:3].capitalize(), g[2]
                    if mm in m_map: order_date = f"{y}-{m_map[mm]}-{d}"
                else:
                    order_date = f"{g[0]}-{g[1]}-{g[2]}"
                break
            except: continue
    
    order_id_match = re.search(r'\b(\d{15,18})\b', ocr_text)
    order_id = order_id_match.group(1) if order_id_match else "Neznano"
        
    # --- Skupni znesek (Total) ---
    total_val = 0.00
    total_match = re.search(r'Total[^\d\n\r]*([\d]+[\.,][\d]{2})', ocr_text, re.IGNORECASE)
    eur_match = re.search(r'EUR[^\d\n\r]*([\d]+[\.,][\d]{2})', ocr_text, re.IGNORECASE)
    all_potential = []
    for m2 in re.finditer(r'([\d]+[\.,][\d]{2})', ocr_text):
        val = float(m2.group(1).replace(',', '.'))
        start = max(0, m2.start() - 20)
        end = min(len(ocr_text), m2.end() + 20)
        context = ocr_text[start:end].lower()
        if 'vat' not in context:
            all_potential.append(val)
    if total_match: total_val = float(total_match.group(1).replace(',', '.'))
    elif eur_match: total_val = float(eur_match.group(1).replace(',', '.'))
    elif all_potential: total_val = max(all_potential)

    # --- Shipping fee ---
    shipping_val = 0.0
    ship_match = re.search(r'Shipping\s*(?:fee)?[^\d\n\r]*([\d]+[\.,][\d]{2})', ocr_text, re.IGNORECASE)
    if ship_match:
        shipping_val = float(ship_match.group(1).replace(',', '.'))

    # DDV faktor (AliExpress racuni imajo DDV vkljucen v skupni znesek, 22%)
    VAT_RATE = 22.0
    vat_factor = 1 + VAT_RATE / 100.0

    # --- Postavke: izvleci artikle iz "Item detail" sekcije ---
    postavke = []

    # Iskanje artiklov v "Item detail" bloku (format: ime, cena in kolicina "€X.XX x1")
    item_section_match = re.search(r'Item\s+detail(.+?)(?:Things to note|$)', ocr_text, re.IGNORECASE | re.DOTALL)
    if item_section_match:
        item_section = item_section_match.group(1)
        # Vsaka vrstica z oznako cene in kolicine
        item_pattern = list(re.finditer(r'(.*?)[€\$]\s*([\d]+[\.,][\d]{2})\s*x\s*(\d+)', item_section, re.IGNORECASE | re.DOTALL))
        for im in item_pattern:
            raw_desc = im.group(1).strip()
            item_price_gross = float(im.group(2).replace(',', '.'))
            item_qty = float(im.group(3))
            # Vzamemo zadnjo neprazno vrstico opisa (OCR pogosto doda store info pred imenom)
            desc_lines = [l.strip() for l in raw_desc.splitlines() if l.strip() and not re.match(r'^\d+$', l.strip())]
            item_desc = desc_lines[-1] if desc_lines else f"Nakup Aliexpress {order_id}"
            item_price_net = round(item_price_gross / vat_factor, 4)
            item_total_gross = round(item_price_gross * item_qty, 2)
            postavke.append({
                "opis": item_desc,
                "kolicina": item_qty,
                "enota_mere": "kos",
                "cena_enote": item_price_net,
                "popust": 0.0,
                "stopnja_ddv": VAT_RATE,
                "znesek_skupaj": item_total_gross
            })

    # Shipping fee kot locena postavka
    if shipping_val > 0:
        ship_net = round(shipping_val / vat_factor, 4)
        postavke.append({
            "opis": "Shipping fee",
            "kolicina": 1.0,
            "enota_mere": "kos",
            "cena_enote": ship_net,
            "popust": 0.0,
            "stopnja_ddv": VAT_RATE,
            "znesek_skupaj": shipping_val
        })

    # Ce ni nobene postavke, dodaj genericno
    if not postavke:
        base_val_gen = round(total_val / vat_factor, 4)
        postavke.append({
            "opis": f"Nakup Aliexpress {order_id}",
            "kolicina": 1.0,
            "enota_mere": "kos",
            "cena_enote": base_val_gen,
            "popust": 0.0,
            "stopnja_ddv": VAT_RATE,
            "znesek_skupaj": total_val
        })

    base_val = round(total_val / vat_factor, 2)
    vat_val = round(total_val - base_val, 2)
    
    return {
        "stevilka": order_id,
        "datum_izdaje": order_date,
        "datum_zapadlosti": order_date,
        "datum_storitve_od": order_date,
        "datum_storitve_do": order_date,
        # AliExpress racuni so vedno placani z Visa poslovno kartico
        "placano": True,
        "nacin_placila": "Poslovna kartica",
        "datum_placila": order_date,
        "partner": {
            "naziv": "Aliexpress",
            "davcna_stevilka": "NL826439810B01",
            "ulica": "", "postna_stevilka": "", "kraj": "", "drzava": "Kitajska",
            "zavezanec_za_ddv": False,
            "tuji_partner_neprebran": False
        },
        "znesek_skupaj": total_val,
        "znesek_brez_ddv": base_val,
        "znesek_ddv": vat_val,
        "valuta": "EUR",
        "tecaj": 1.0,
        "postavke": postavke
    }

def extract_generic_pdf(content):
    """Generični parser PDF računov - deluje z večino SLO in tujih dobaviteljev."""
    pdf_text = ""
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            for page in pdf.pages:
                txt = page.extract_text()
                if txt: pdf_text += txt + "\n"
    except Exception as e:
        print(f"PDF Error: {e}")

    if not pdf_text.strip():
        # Skenirani/slikovni PDF - ni besedila. Uporabimo invoice_ocr.
        try:
            return invoice_ocr.process_invoice_data(content, "imported.pdf")
        except:
            return None
        
    try:
        with open("pdf_debug.txt", "w", encoding="utf-8") as f:
            f.write(pdf_text)
    except:
        pass
        
    # Globalno čiščenje problematičnih znakov (Artlist em-dash sredi besed, itd.)
    pdf_text = pdf_text.replace('\u2014', '').replace('\u2013', '-')

    def cn(s):
        """Pretvori evropski format številke v float."""
        if not s: return 0.0
        s = s.strip().rstrip('€').strip()
        if ',' in s and '.' in s:
            s = s.replace('.', '').replace(',', '.') if s.rfind(',') > s.rfind('.') else s.replace(',', '')
        elif ',' in s:
            s = s.replace(',', '.')
        try: return round(float(s), 2)
        except: return 0.0

    def pd(raw):
        """Pretvori niz datuma v YYYY-MM-DD."""
        if not raw: return datetime.now().strftime("%Y-%m-%d")
        raw = raw.strip()
        mm = {'jan':'01','feb':'02','mar':'03','apr':'04','maj':'05','may':'05',
              'jun':'06','jul':'07','avg':'08','aug':'08','sep':'09',
              'okt':'10','oct':'10','nov':'11','dec':'12'}
        m = re.search(r'(\d{1,2})[.\s]+(\d{1,2})[.\s]+(\d{4})', raw)
        if m: return f"{m.group(3)}-{m.group(2).zfill(2)}-{m.group(1).zfill(2)}"
        m = re.search(r'(\d{1,2})[.\s]+([a-z]{3})[.\s]+(\d{4})', raw, re.I)
        if m and m.group(2).lower() in mm: return f"{m.group(3)}-{mm[m.group(2).lower()]}-{m.group(1).zfill(2)}"
        m = re.search(r'([A-Za-z]{3,9})\s+(\d{1,2})[,.]?\s+(\d{4})', raw)
        if m and m.group(1).lower()[:3] in mm: return f"{m.group(3)}-{mm[m.group(1).lower()[:3]]}-{m.group(2).zfill(2)}"
        return datetime.now().strftime("%Y-%m-%d")

    def first_match(patterns, text):
        for pat in patterns:
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                v = m.group(1).strip()
                if v: return v
        return ""

    # ---- ŠTEVILKA RAČUNA ----
    stevilka = first_match([
        r'(?:Številka\s+ra[cč]una\s*:\s*|Številka\s+dokumenta\s*:\s*)([A-Z0-9][A-Z0-9\-_/\.]{1,30})',
        r'(?:Invoice\s+#\s*|Invoice\s+No\.?\s*:?\s*)([A-Z0-9][\w\-]{1,30})',
        r'(?:Interna\s+številka\s+dok\.\s*:\s*)([A-Z0-9][\w\-]{1,20})',
        r'(?:RA[CČ]UN\s+ŠT\.|Ra[cč]un\s+(?:št\.|#))\s*:?\s*([A-Z0-9][\w\-/\.]{1,30})',
        r'(?<![a-zA-Z])(?:Številka|Stevilka)\s*:\s*([A-Z0-9][\w/\-\.]{1,20})',
        r'ORDER NUMBER\s*[\n\r]*\s*#?([A-Z0-9]+)', # Sufio / Fanatec
        r'INVOICE:\s*[\n\r]*.*?\b([A-Z][0-9]{6,10})\b', # Sufio / Fanatec
        r'RAČUN\s+([0-9]+/[0-9]+)',  # BM Racun
        r'RA\s*UN[^\d]+([1-9][A-Z0-9\-_/\.]{5,20})',  # Tuli
        r'Interna\s+številka\s+([\w\-]{3,25})',
        r'Št\.\s*ra[cč]una\s*(?:Številka\s+kupca)?.*?\n.*?\b(\d+-\d+-\d+)\b', # Conrad oblika s tabelo pod "Račun"
        r'(?:Vaša\s+oznaka.*?Št\.\s+računa.*?)(\d[\w\-/\.]{3,20})(?:\s+\d)',  # Conrad stara oblika
    ], pdf_text)
    if not stevilka or len(stevilka) < 2: stevilka = "Neznano"

    # ---- DATUM RAČUNA ----
    datum_raw = first_match([
        r'Datum\s+ra[cč]una/dostave.*?\n.*?\b(\d{1,2}\.\d{1,2}\.\d{4})\b', # Conrad oblika s tabelo
        r'(?:Datum\s+(?:in\s+ura\s+)?ra[cč]una|Datum\s+dokumenta)\s*[:\s,]+\s*(\d{1,2}[.\s]+\d{1,2}[.\s]+\d{4})',
        r'ISSUE DATE:\s*[\n\r]*\s*([A-Za-z]+\s+\d{1,2}[,.]?\s+\d{4})', # Sufio / Fanatec
        r'(?:Datum\s+izdaje)\s*[:\s]+\n?(\d{1,2}\.\s*\d{1,2}\.\s*\d{4})',
        r'(?:Invoice\s+Date)\s+[A-Z]?\u2014?([A-Za-z]{2,9}\s+\d{1,2}[,.]?\s+\d{4})',  # Artlist
        r'(?:Datum:\s*)(\d{1,2}\.\d{1,2}\.\d{4})',
        # Google oblika: "31. jan. 2026"
        r'(\d{1,2}\.\s+[a-z]{3}\.\s+\d{4})',
        # Tuli: "Datum ra una: 12.01.2026 ob"
        r'Datum\s+ra\s*una:\s*(\d{1,2}\.\d{2}\.\d{4})',
        # IKEA/BM fallback: DD. M. YYYY ali DD.MM.YYYY v dokumentu
        r'(\d{2}\.\d{2}\.\d{4})\s+(?:\d{2}:\d{2})',
        r',\s*(\d{1,2}\.\d{1,2}\.\d{4})',  # BM: Celje, 26.01.2026
    ], pdf_text)
    datum_izdaje = pd(datum_raw)

    # ---- DATUM ZAPADLOSTI ----
    zap_raw = first_match([
        r'(?:Zapadlost\s+ra[cč]una|Zapadlost|Datum\s+valute|VALUTA)\s*[:\s]+(\d{1,2}[.\s]+\d{1,2}[.\s]+\d{4})',
        r'(?:Zapadlost:)\s*(\d{1,2}\.\d{1,2}\.\d{4})',
    ], pdf_text)
    datum_zapadlosti = pd(zap_raw) if zap_raw else datum_izdaje

    # ---- SKUPNI ZNESEK ----
    total_val = 0.0
    for pat in [
        r'(?:Za\s+pla[cč]ilo\s+EUR\s*:|ZA\s+PLA[CČ]ILO[:\s]*EUR)[:\s€]*([0-9]+[,\.][0-9]{2})',
        r'(?:Za\s+pla[cč]ilo\s+EUR\s*:?)\s+([0-9]+[,\.][0-9]{2})',
        r'Skupaj\s+za\s+pla[cč]ilo\s+EUR\s+([0-9]+[,\.][0-9]{2})',
        r'(?:Skupaj\s+za\s+pla[cč]ilo)[:\s€]*([0-9]+[,\.][0-9]{2})',
        r'(?:Skupni\s+znesek(?:\s+v\s+valuti\s+EUR)?)[:\s€]*([0-9]+[,\.][0-9]{2})',
        r'(?:Znesek\s+za\s+pla[cč]\s*ilo)[:\s€]*([0-9]+[,\.][0-9]{2})', # Conrad "plač ilo"
        r'(?:Pla[cč]ano|PLA.ANO)[:\s€]*([0-9]+[,\.][0-9]{2})\s+EUR',  # Temu/Tuli
        r'SKUPAJ\s+RA[^\s]*\s*UN\s+EUR\s+([0-9]+[,\.][0-9]{2})',  # Tuli encoding
        r'N\s+ZA\s+PLA[^\s]*\s*ILO\s+EUR\s+([0-9]+[,\.][0-9]{2})',  # Tuli encoding
        r'(?:Invoice\s+Amou[n\u2014\-]*t)[:\s€]*([0-9]+[,\.][0-9]{2})',
        r'(?:Total)[:\s]*([0-9]+[,\.][0-9]{2})\s*€',
        r'([0-9]+[,\.][0-9]{2})\s+Za\s+pla[cč]ilo\s+EUR',  # GMT
    ]:
        m = re.search(pat, pdf_text, re.IGNORECASE)
        if m:
            v = cn(m.group(1))
            if v > 0: total_val = v; break

    # Fallback: DDV rekapitulacija
    if total_val == 0:
        tbl = re.search(r'(?:Skupaj|Total)\s+[0-9,\.]+\s+[0-9,\.]+\s+([0-9]+[,\.][0-9]{2})', pdf_text, re.IGNORECASE)
        if tbl: total_val = cn(tbl.group(1))
    # Fallback2: max znesek z EUR simbolom v dokumentu
    if total_val == 0:
        all_eur = re.findall(r'([0-9]+[,\.][0-9]{2})\s*(?:EUR|€)', pdf_text)
        if all_eur:
            total_val = max(cn(x) for x in all_eur)

    # ---- OSNOVA (BREZ DDV) ----
    net_val = 0.0
    for pat in [
        r'(?:Neto\s+znesek|Znesek\s+brez\s+DDV|VREDNOST\s+brez\s+DDV|Skupaj\s+brez\s+DDV)\s*[:\s€]*([0-9]+[,\.][0-9]{2})',
        r'DDV\s+22[,\.]0+%\s+od\s+osnove\s+([0-9]+[,\.][0-9]{2})',
        r'(?:Osnova\s+za\s+DDV|Osnova\s+DDV)\s*[:\s]*([0-9]+[,\.][0-9]{2})',
        r'Stopnja\s+22[,\.]?0?\s*%\s+([0-9]+[,\.][0-9]{2})',
        r'(?:D[01]\s+-[^0-9]+(?:22|0)[,\.]?0*%)\s+([0-9]+[,\.][0-9]{2})',
        # Shopster: DDV rekapitulacija tabela "22 % 36,60 8,05 44,65"
        r'22\s*%\s+([0-9]+[,\.][0-9]{2})\s+[0-9]+[,\.][0-9]{2}\s+[0-9]+[,\.][0-9]{2}',
        # GMT: Osnova DDV v tabeli DAVČNE STOPNJE
        r'22%\s+([0-9]+[,\.][0-9]{2})\s+[0-9]+[,\.][0-9]{2}\s+[0-9]+[,\.][0-9]{2}',
    ]:
        m = re.search(pat, pdf_text, re.IGNORECASE)
        if m:
            v = cn(m.group(1))
            if v > 0: net_val = v; break

    # ---- DDV ZNESEK ----
    vat_val = 0.0
    for pat in [
        r'DDV\s+\(?22[,\.]0?%?\)?\s+([0-9]+[,\.][0-9]{2})',
        r'DDV\s+22[,\.]\d+%?\s+(?:od\s+osnove\s+[0-9,\.]+\s+EUR\s+)?([0-9]+[,\.][0-9]{2})',
        r'(?:Znesek\s+davka|Znesek\s+DDV)\s+([0-9]+[,\.][0-9]{2})',
        r'22\s*%\s+[0-9,\.]+\s+([0-9]+[,\.][0-9]{2})',
    ]:
        m = re.search(pat, pdf_text, re.IGNORECASE)
        if m:
            v = cn(m.group(1))
            if v > 0: vat_val = v; break

    # Posebni primeri: 0% DDV (reverse charge - Google Ads, Artlist)
    explicit_zero_vat = bool(re.search(r'DDV\s*\(0%\)|0%.*reverse\s+charge|VAT\s+Exemption|self.account.*VAT', pdf_text, re.I))

    # Izračun in uskladitev zneskov
    if total_val > 0 and net_val > 0:
        vat_val = round(total_val - net_val, 2)
    elif total_val > 0 and net_val == 0 and vat_val == 0:
        if explicit_zero_vat:
            net_val = total_val  # 0% DDV
        else:
            net_val = round(total_val / 1.22, 2); vat_val = round(total_val - net_val, 2)
    elif total_val > 0 and net_val == 0 and vat_val > 0:
        net_val = round(total_val - vat_val, 2)
    elif total_val == 0 and net_val > 0:
        total_val = round(net_val + vat_val, 2)

    # ---- DOBAVITELJ (PARTNER) ----
    # Poišči ID za DDV dobavitelja (izključi kupčevo SI11648236)
    partner_naziv = "Neznan dobavitelj"
    partner_davcna = ""
    partner_drzava = "Slovenija"

    # Znani tuji dobavitelji
    if re.search(r'google\s+ireland|google\s+ads', pdf_text, re.I):
        partner_naziv = "Google Ireland Limited"; partner_davcna = "IE6388047V"; partner_drzava = "Irska"
    elif re.search(r'artlist', pdf_text, re.I):
        partner_naziv = "Artlist UK Ltd"; partner_davcna = "GB770403942"; partner_drzava = "Združeno kraljestvo"
    elif re.search(r'PO-\d{3}-\d+|temu\.com', pdf_text, re.I):
        partner_naziv = "Temu"; partner_drzava = "Kitajska"
    elif re.search(r'aliexpress', pdf_text, re.I):
        partner_naziv = "Aliexpress"; partner_drzava = "Kitajska"
    else:
        # SLO dobavitelji: ID za DDV iz prve SI... številke ki ni kupčeva
        vat_matches = re.findall(r'(?:ID\s+(?:za|za:)\s+DDV|ID\s+DDV|Za\s+DDV)[:\s]+SI(\d{8})', pdf_text, re.I)
        vat_matches += re.findall(r'VAT\s+Registration\s+number\s*:\s*([A-Z0-9]+)', pdf_text, re.I)
        for v in vat_matches:
            if v != '11648236':  # Izključi kupčevo DAV
                partner_davcna = v; break

        # Posebni primeri dobaviteljev na podlagi celotnega besedila
        tl = pdf_text.lower()
        if 'mimovrste' in tl: partner_naziv = "Mimovrste d.o.o."
        elif 'shoppster' in tl: partner_naziv = "Shoppster d.o.o."
        elif 'ikea' in tl: partner_naziv = "IKEA Slovenija d.o.o."
        elif 'bauhaus' in tl: partner_naziv = "BAUHAUS d.o.o."
        elif 'conrad' in tl: partner_naziv = "Conrad Electronic d.o.o."
        elif 'b&m' in tl or 'eloksiranje' in tl: partner_naziv = "ELOKSIRANJE B&M d.o.o."
        elif 'gmt' in tl: partner_naziv = "GMT d.o.o."
        
        if partner_naziv == "Neznan dobavitelj":
            # Ime dobavitelja: prve vrstice dokumenta (pred kupcem)
            lines = [l.strip() for l in pdf_text.split('\n') if l.strip()]
            buyer_keywords = ['miha kadiš', 'sim 83', 'simulatorji', 'dobja vas 253', 'kadiš s.p', 'kupec',
                              'stran 1', 'stran 2', 'stran\xa0', 'st.kopije', 'št.kopije', 'račun za gosta',
                              'dobavitelj:', 'račun', 'sklicna', 'konstantni', 'ra\u010dun', 's.p. celje', 'ravne na koro',
                              'invoice supplier', 'client', 'prejemnik', 'izdajatelj']
            company_keywords = ['d.o.o', 'd.d.', 's.p.', 'k.d.', 'ltd', 'limited', 'gmbh', 'inc']
            skip_starts = ('Tel', 'Fax', 'E-po', 'info@', 'www.', 'Stran', 'ZOI', 'EOR', 'IBAN', 'Mat', 'ID', 'Kontaktni', 'Datum', 'Valuta', 'Issue Date', 'Order Number', 'Invoice:')
            for line in lines[:25]:
                ll = line.lower()
                if any(k in ll for k in buyer_keywords): continue
                if len(line) < 4: continue
                if re.match(r'^[\d\s\.\-:/]+$', line): continue
                if line.startswith(skip_starts): continue
                
                if any(k in ll for k in company_keywords):
                    partner_naziv = line
                    break
                if partner_davcna and len(line) > 5 and not any(k in ll for k in ['slovenija', 'ljubljana', 'celje']):
                    partner_naziv = line
                    break

        # Identifikacija države iz davčne številke
        if partner_davcna:
            prefiks = partner_davcna[:2].upper()
            drzave_map = {'SI': 'Slovenija', 'AT': 'Avstrija', 'DE': 'Nemčija', 'IT': 'Italija', 'HR': 'Hrvaška', 'HU': 'Madžarska', 'GB': 'Združeno kraljestvo', 'IE': 'Irska', 'NL': 'Nizozemska', 'FR': 'Francija', 'ES': 'Španija', 'BE': 'Belgija', 'CZ': 'Češka', 'PL': 'Poljska'}
            if prefiks in drzave_map:
                partner_drzava = drzave_map[prefiks]

    stopnja_ddv = 0 if vat_val == 0 else 22
    
    # Hevristični poizkus branja postavk računa (Količina * Cena = Skupaj)
    postavke = []
    try:
        for line in pdf_text.split('\n'):
            line = line.strip()
            if len(line) < 10: continue
            # Preskoči vrstice ki vsebujejo ključne besede za rekapitulacijo
            if re.search(r'(skupaj|ddv|pla[cč]ilo|znesek|osnova|popust|zapadlost|valuta|stran|iban|dobropis|podpis)', line, re.I): continue

            # --- OBLIKA F: Minimax / E-računi s polno davčno tabelo ---
            # Primer: 001 Delovna ura (60 min) 1,00 kos 35,00 0,00 D1 22,0 35,00
            m_full = re.search(
                r'^(?:\d{3,5}\s+)?(.+?)\s+(\d+[,\.]\d{2})\s+(?:kos|kg|m|kom|ur|h|uro|ura|kosa|kosi|kosov|lit|l|par|kpl|pak|pc|pcs|stk|pz|x|kom\.?)\s+([\d]+[,\.]\d{2,4})\s+([\d]+[,\.]\d{2,4})\s+(?:[A-Z0-9]{1,3})\s+([\d]+[,\.]\d{1,2})\s+([\d]+[,\.]\d{2,4})\s*$',
                line, re.I)
            if m_full:
                opis = m_full.group(1).strip()
                kol = cn(m_full.group(2))
                cena = cn(m_full.group(3))
                rabat = cn(m_full.group(4))
                ddv_item = cn(m_full.group(5))
                sk = cn(m_full.group(6))
                if kol > 0 and cena > 0:
                    postavke.append({
                        "opis": opis,
                        "kolicina": kol,
                        "cena_enote": sk / kol if kol > 0 else cena,
                        "stopnja_ddv": ddv_item,
                        "znesek_skupaj": sk
                    })
                    continue

            # --- OBLIKA A: Conrad/Reichelt/Farnell ---
            # npr. "839605 Vijak s cilind. 1PAK K7 12,29 12,29 14,99 14,99"
            # Stolpci: (šifra) opis kol+EM (DDV_koda) cena_neto vrednost_neto cena_ddv vrednost_ddv
            m4 = re.search(
                r'^(?:\d{4,8}\s+)?(.+?)\s+(\d+)\s*(?:PAK|KOM|PC|PCS|KOS|STK|PZ|ST)\b.*?'
                r'([\d]+[,\.]\d{2,4})\s+([\d]+[,\.]\d{2,4})\s+([\d]+[,\.]\d{2,4})\s+([\d]+[,\.]\d{2,4})\s*$',
                line, re.I)
            if m4:
                opis = m4.group(1).strip().split('\t')[0].strip()
                kol = float(m4.group(2))
                # Zadnja 2 stolpca sta cena z DDV in vrednost z DDV
                cena_ddv = cn(m4.group(5))
                sk_ddv = cn(m4.group(6))
                if kol > 0 and cena_ddv > 0 and abs((kol * cena_ddv) - sk_ddv) <= max(0.10, sk_ddv * 0.01):
                    postavke.append({
                        "opis": opis,
                        "kolicina": kol,
                        "cena_enote": cena_ddv,
                        "stopnja_ddv": stopnja_ddv,
                        "znesek_skupaj": sk_ddv
                    })
                    continue

            # --- OBLIKA C: Conrad postavke brez količine (npr. Pavšal za prevoz) ---
            # "Pavšal za prevoz    4,92   4,92   6,00   6,00"
            m_no_qty = re.search(
                r'^(.+?)\s+([\d]+[,\.]\d{2,4})\s+([\d]+[,\.]\d{2,4})\s+([\d]+[,\.]\d{2,4})\s+([\d]+[,\.]\d{2,4})\s*$',
                line, re.I)
            if m_no_qty:
                opis = m_no_qty.group(1).strip()
                cena_ddv = cn(m_no_qty.group(4))
                sk_ddv = cn(m_no_qty.group(5))
                # Za postavko brez količine preverimo, ali sta cena in znesek enaka (količina = 1)
                if cena_ddv > 0 and abs(cena_ddv - sk_ddv) <= max(0.05, sk_ddv * 0.01):
                    postavke.append({
                        "opis": opis,
                        "kolicina": 1.0,
                        "cena_enote": cena_ddv,
                        "stopnja_ddv": stopnja_ddv,
                        "znesek_skupaj": sk_ddv
                    })
                    continue

            # --- OBLIKA D: GMT format ---
            # "11298216 SVEČKA ŽARILNA 4,00 KOM 23,85 35,00 22,00 62,01"
            # Stolpci: [šifra] Naziv Kol EM MPC_Cena Rabat DDV MPC_Vrednost
            m_gmt = re.search(
                r'^(?:[\w\-]{3,20}\s+)?(.+?)\s+(\d+[,\.]\d{2})\s*(?:KOM|KOS|KPL|L|KG|M|PZ|STK|PAR)\s+'
                r'([\d]+[,\.]\d{2,4})\s+([\d]+[,\.]\d{2})\s+([\d]+[,\.]\d{2})\s+([\d]+[,\.]\d{2})\s*$',
                line, re.I)
            if m_gmt:
                opis = m_gmt.group(1).strip()
                kol = cn(m_gmt.group(2))
                cena = cn(m_gmt.group(3)) # MPC cena pred popustom
                rabat = cn(m_gmt.group(4))
                ddv_item = cn(m_gmt.group(5))
                sk = cn(m_gmt.group(6))   # MPC Vrednost
                izracunano = (kol * cena) * (1 - rabat / 100)
                if kol > 0 and cena > 0 and abs(izracunano - sk) <= max(0.10, sk * 0.02):
                    postavke.append({
                        "opis": opis,
                        "kolicina": kol,
                        "cena_enote": round(sk / kol, 4) if kol > 0 else cena,
                        "stopnja_ddv": ddv_item,
                        "znesek_skupaj": sk
                    })
                    continue

            # --- OBLIKA B: Standardna tabela (opis kolicina [enota] cena skupaj) ---
            m = re.search(
                r'^(.+?)\s+(\d+[,\.]?\d*)\s*'
                r'(?:kos|kg|m|kom|ur|h|uro|ura|kosa|kosi|kosov|lit|l|par|kpl|pak|pc|pcs|stk|pz|x|kom\.?)\s*'
                r'([\d]+[,\.]\d{2,4})\s+([\d]+[,\.]\d{2,4})\s*$',
                line, re.I)
            if m:
                opis = m.group(1).strip()
                kol = cn(m.group(2))
                cena = cn(m.group(3))
                sk = cn(m.group(4))
                # Sanity check: Količina * Cena enote = Skupaj (+- 2%)
                if kol > 0 and cena > 0 and abs((kol * cena) - sk) <= max(0.05, sk * 0.02):
                    postavke.append({
                        "opis": opis,
                        "kolicina": kol,
                        "cena_enote": cena,
                        "stopnja_ddv": stopnja_ddv,
                        "znesek_skupaj": sk
                    })
                    continue

            # --- OBLIKA E: Sufio / Fanatec format ---
            # "ClubSport Button Cluster Pack SKU: CS_BCP 2 39.95 €79.90 €14.41"
            m_sufio = re.search(
                r'^(.+?)\s+(\d+)\s+([\d\.,]+)\s+[€$]?([\d\.,]+)\s+[€$]?([\d\.,]+)$',
                line, re.I)
            if m_sufio:
                opis = m_sufio.group(1).strip()
                kol = float(m_sufio.group(2))
                cena = cn(m_sufio.group(3))
                sk = cn(m_sufio.group(4))
                if kol > 0 and cena > 0 and abs((kol * cena) - sk) <= max(0.05, sk * 0.02):
                    postavke.append({
                        "opis": opis,
                        "kolicina": kol,
                        "cena_enote": cena,
                        "stopnja_ddv": stopnja_ddv,
                        "znesek_skupaj": sk
                    })
                    continue

            # --- OBLIKA G: Shoppster / Maloprodaja (opis EM kol cena [ddv%] [popust] skupaj) ---
            # "0709713 UGREEN DP na HDMI kabel KOM 2 12,90 22% 0 25,80"
            m_shop = re.search(
                r'^(?:\d{3,10}\s+)?(.+?)\s+(KOM|KOS|KG|L|M|KPL|PAK|PC|PCS|KOM\.?|KOSA|KOSI)\s+'
                r'(\d+[,\.]?\d*)\s+([\d]+[,\.]\d{2,4})\s+(?:(\d+(?:[,\.]\d+)?)\s*%\s+)?(?:(\d+(?:[,\.]\d+)?)\s+)?([\d]+[,\.]\d{2,4})\s*$',
                line, re.I)
            if m_shop:
                opis = m_shop.group(1).strip()
                em = m_shop.group(2)
                kol = cn(m_shop.group(3))
                cena = cn(m_shop.group(4))
                ddv_p = cn(m_shop.group(5)) if m_shop.group(5) else stopnja_ddv
                popust = cn(m_shop.group(6)) if m_shop.group(6) else 0.0
                sk = cn(m_shop.group(7))
                
                # Sanity check
                calc = kol * cena * (1 - popust / 100)
                if kol > 0 and cena > 0 and abs(calc - sk) <= max(0.10, sk * 0.02):
                    postavke.append({
                        "opis": opis,
                        "kolicina": kol,
                        "cena_enote": cena,
                        "stopnja_ddv": ddv_p,
                        "znesek_skupaj": sk,
                        "enota_mere": em.lower()
                    })
                    continue
    except Exception as e:
        print(f"Napaka pri razčlenjevanju postavk: {e}")

    # Prilagoditev: Ce so izluscene postavke brez DDV (njihova vsota je blizu net_val),
    # pretvorimo znesek_skupaj v bruto. Ce so cene ze bruto, pa cena_enote pretvorimo v neto (UI jo sam mnozi)!
    if postavke and stopnja_ddv > 0:
        sum_skupaj = sum(p["znesek_skupaj"] for p in postavke)
        if abs(sum_skupaj - net_val) < abs(sum_skupaj - total_val):
            # Cene so bile NETO -> znesek_skupaj pretvorimo v bruto
            for p in postavke:
                ddv_p = p.get("stopnja_ddv", stopnja_ddv)
                p["znesek_skupaj"] = round(p["znesek_skupaj"] * (1 + ddv_p / 100), 2)
        else:
            # Cene so bile BRUTO -> cena_enote pretvorimo v neto
            for p in postavke:
                ddv_p = p.get("stopnja_ddv", stopnja_ddv)
                p["cena_enote"] = round(p["cena_enote"] / (1 + ddv_p / 100), 4)

    # Pocisti opise: odstrani vodece stevilke vrstice (npr. "1 ", "001 ") in morebitni DDV%
    for p in postavke:
        opis = p["opis"].strip()
        opis = re.sub(r'^\d{1,5}\s+', '', opis)          # "1 Alu profil" -> "Alu profil"
        opis = re.sub(r'\s+\d{1,2}[,.]\d{2}\s*$', '', opis)  # trailing DDV% "22,00"
        p["opis"] = opis.strip()

    # Fallback na generično postavko, če heuristika ni našla nič pametnega
    if not postavke:
        postavke = [{
            "opis": f"Uvoz računa {stevilka}",
            "kolicina": 1,
            "cena_enote": net_val,
            "stopnja_ddv": stopnja_ddv,
            "znesek_skupaj": total_val,
        }]

    return {
        "stevilka": stevilka,
        "datum_izdaje": datum_izdaje,
        "datum_zapadlosti": datum_zapadlosti,
        "datum_storitve_od": datum_izdaje,
        "datum_storitve_do": datum_izdaje,
        "partner": {
            "naziv": partner_naziv,
            "davcna_stevilka": partner_davcna,
            "ulica": "", "postna_stevilka": "", "kraj": "",
            "drzava": partner_drzava,
            "zavezanec_za_ddv": bool(partner_davcna),
        },
        "znesek_skupaj": total_val,
        "znesek_brez_ddv": net_val,
        "znesek_ddv": vat_val,
        "valuta": "EUR",
        "tecaj": 1.0,
        "placan": False,
        "postavke": postavke
    }

def extract_temu_pdf(content):
    """Ohranjena za nazaj-kompatibilnost — kliče generični parser."""
    return extract_generic_pdf(content)

# --- DOKUMENTI ---
class DokumentPostavka(BaseModel):
    artikel_id: Optional[int] = None
    opis: str
    kolicina: float
    cena_enote: float
    stopnja_ddv: float = 22
    znesek_skupaj: float
    konto: Optional[str] = None
    popust: float = 0.0
    enota_mere: Optional[str] = 'kos'

class Dokument(BaseModel):
    id: Optional[int] = None
    poslovno_leto: int
    tip: str
    stevilka: Optional[str] = ""
    partner_id: int
    datum_izdaje: str
    datum_zapadlosti: str
    znesek_brez_ddv: float
    znesek_ddv: float
    znesek_skupaj: float
    datum_storitve_od: Optional[str] = ""
    datum_storitve_do: Optional[str] = ""
    status: Optional[str] = "neplačano"
    datum_placila: Optional[str] = ""
    nacin_placila: Optional[str] = ""
    zakljucno_besedilo: Optional[str] = ""
    noga_dokumenta: Optional[str] = ""
    opombe: Optional[str] = ""
    interna_stevilka: Optional[str] = ""
    valuta: Optional[str] = "EUR"
    tecaj: Optional[float] = 1.0
    znesek_v_valuti: Optional[float] = 0.0
    vkljuci_placilo: Optional[bool] = True
    odstotek_placila: Optional[float] = 100.0
    sklic: Optional[str] = ""
    kompenzacija_doc_id: Optional[int] = None
    delno_placano_znesek: Optional[float] = 0.0
    delna_placila: Optional[str] = "[]"
    stotinska_izravnava: Optional[float] = 0.0
    # K3 — ZDDV-1, čl. 76a: Samoobdavčitev (reverse charge) za tuje storitve
    samoobdavcitev: Optional[bool] = False
    stopnja_ddv_samo: Optional[float] = 22.0
    postavke: List[DokumentPostavka]

@app.delete("/api/dokumenti/{id}")
def delete_dokument(id: int, force: bool = False):
    try:
        conn = database.get_db()
        cursor = conn.cursor()
        # Faza 2: Preverjanje hramba roka pred brisanjem (ZDDV-1, čl. 85)
        #if not force:
        #    cursor.execute("SELECT datum_izdaje, tip, hramba_zakljucena FROM dokumenti WHERE id = ?", (id,))
        #    doc_row = cursor.fetchone()
        #    if doc_row:
        #        h = _preveri_hrambo(doc_row['datum_izdaje'] or '', doc_row['tip'] or '')
        #        if not h['dovoljeno']:
        #            conn.close()
        #            return {"status": "warning", "hramba_do": h['hramba_do'],
        #                    "let": h['let'], "message": h['message']}
        # Obstoječa logika brisanja — nedotaknjena
        cursor.execute("DELETE FROM dokumenti_postavke WHERE dokument_id = ?", (id,))
        cursor.execute("DELETE FROM dokumenti WHERE id = ?", (id,))
        conn.commit()
        conn.close()
        return {"status": "success"}
    except Exception as e:
        if 'conn' in locals(): conn.close()
        print(f"Napaka pri brisanju dokumenta {id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Napaka pri brisanju: {str(e)}")


@app.get("/api/dokumenti/check_stevilka")
def check_stevilka(stevilka: str, tip: str, exclude_id: Optional[int] = None):
    """Preveri, ali dokument s to številko že obstaja."""
    conn = database.get_db()
    cursor = conn.cursor()
    if exclude_id:
        cursor.execute(
            "SELECT id, stevilka, partner_id FROM dokumenti WHERE tip = ? AND stevilka = ? AND id != ?",
            (tip, stevilka.strip(), exclude_id)
        )
    else:
        cursor.execute(
            "SELECT id, stevilka, partner_id FROM dokumenti WHERE tip = ? AND stevilka = ?",
            (tip, stevilka.strip())
        )
    row = cursor.fetchone()
    conn.close()
    if row:
        return {"obstaja": True, "id": row["id"]}
    return {"obstaja": False}

def _preveri_hrambo(datum_izdaje: str, tip: str) -> dict:
    """
    Faza 2 — ZDDV-1, čl. 85: Preveri če je listino še dovoljeno brisati.
    DDV evidence (izdani/prejeti računi, dobropisi): 10 let hramba.
    Ostale listine (izpiski, PN, plače): 5 let.
    Vrne: {'dovoljeno': bool, 'hramba_do': str, 'let': int, 'message': str}
    """
    from datetime import date
    DDV_TIPI = ['izdani_racuni', 'prejeti_racuni', 'dobropisi', 'prejeti_dobropisi']
    let = 10 if tip in DDV_TIPI else 5
    try:
        d = date.fromisoformat(str(datum_izdaje)[:10])
        hramba_do = d.replace(year=d.year + let)
        dovoljeno = date.today() >= hramba_do
        return {
            'dovoljeno': dovoljeno,
            'hramba_do': hramba_do.isoformat(),
            'let': let,
            'message': (
                f"Ta listina mora biti hranjena do {hramba_do.strftime('%d.%m.%Y')} "
                f"({let} let po ZDDV-1/SRS). "
                f"Za prisilno brisanje pošljite zahtevo z ?force=true."
            ) if not dovoljeno else ''
        }
    except Exception:
        return {'dovoljeno': True, 'hramba_do': '', 'let': 0, 'message': ''}


def generate_eslog_xml(inv, company, partner, items):
    import xml.etree.ElementTree as ET
    from xml.sax.saxutils import escape
    
    def parse_posta_kraj(pk):
        if not pk:
            return "", ""
        m = re.search(r'(\d{4})\s+(.+)', pk)
        if m:
            return m.group(1), m.group(2)
        return "", pk

    supplier_zip, supplier_city = parse_posta_kraj(company.get('posta_kraj', ''))
    customer_zip = partner.get('postna_stevilka', '')
    customer_city = partner.get('kraj', '')
    
    ET.register_namespace('', 'urn:oasis:names:specification:ubl:schema:xsd:Invoice-2')
    ET.register_namespace('cac', 'urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2')
    ET.register_namespace('cbc', 'urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2')
    
    root = ET.Element('{urn:oasis:names:specification:ubl:schema:xsd:Invoice-2}Invoice')
    
    customization_id = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}CustomizationID')
    customization_id.text = 'urn:cen.eu:en16931:2017#compliant#urn:epos.si:eslog:2.0'
    
    profile_id = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ProfileID')
    profile_id.text = 'urn:fdc:peppol.eu:poacc:billing:01:1.0'
    
    doc_id = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
    doc_id.text = str(inv.get('stevilka', ''))
    
    issue_date = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}IssueDate')
    issue_date.text = str(inv.get('datum_izdaje', ''))
    
    due_date = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}DueDate')
    due_date.text = str(inv.get('datum_zapadlosti', ''))
    
    invoice_type = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}InvoiceTypeCode')
    invoice_type.text = '381' if inv.get('tip') in ['dobropis', 'dobropisi', 'prejeti_dobropisi'] else '380'
    
    currency = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}DocumentCurrencyCode')
    currency.text = 'EUR'
    
    if inv.get('datum_storitve_do') or inv.get('datum_storitve_od'):
        delivery = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}Delivery')
        actual_date = ET.SubElement(delivery, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ActualDeliveryDate')
        actual_date.text = str(inv.get('datum_storitve_do') or inv.get('datum_storitve_od') or inv.get('datum_izdaje'))
    
    supplier_party = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}AccountingSupplierParty')
    party = ET.SubElement(supplier_party, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}Party')
    
    party_name = ET.SubElement(party, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}PartyName')
    name = ET.SubElement(party_name, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}Name')
    name.text = str(company.get('naziv', ''))
    
    postal_addr = ET.SubElement(party, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}PostalAddress')
    street = ET.SubElement(postal_addr, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}StreetName')
    street.text = str(company.get('ulica', ''))
    if supplier_zip:
        p_zone = ET.SubElement(postal_addr, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}PostalZone')
        p_zone.text = str(supplier_zip)
    city = ET.SubElement(postal_addr, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}CityName')
    city.text = str(supplier_city)
    country = ET.SubElement(postal_addr, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}Country')
    c_code = ET.SubElement(country, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}IdentificationCode')
    c_code.text = 'SI'
    
    supplier_vat = str(company.get('davcna_stevilka', '')).strip()
    if supplier_vat:
        vat_clean = re.sub(r'[^0-9]', '', supplier_vat)
        vat_formatted = f"SI{vat_clean}" if company.get('zavezanec_za_ddv') else vat_clean
        
        party_tax = ET.SubElement(party, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}PartyTaxScheme')
        company_id = ET.SubElement(party_tax, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}CompanyID')
        company_id.text = vat_formatted
        tax_scheme = ET.SubElement(party_tax, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}TaxScheme')
        tax_id = ET.SubElement(tax_scheme, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
        tax_id.text = 'VAT'
        
    party_legal = ET.SubElement(party, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}PartyLegalEntity')
    reg_name = ET.SubElement(party_legal, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}RegistrationName')
    reg_name.text = str(company.get('naziv', ''))
    
    customer_party = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}AccountingCustomerParty')
    c_party = ET.SubElement(customer_party, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}Party')
    
    c_party_name = ET.SubElement(c_party, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}PartyName')
    c_name = ET.SubElement(c_party_name, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}Name')
    c_name.text = str(partner.get('naziv', ''))
    
    c_postal_addr = ET.SubElement(c_party, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}PostalAddress')
    c_street = ET.SubElement(c_postal_addr, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}StreetName')
    c_street.text = str(partner.get('ulica', ''))
    if customer_zip:
        c_p_zone = ET.SubElement(c_postal_addr, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}PostalZone')
        c_p_zone.text = str(customer_zip)
    c_city = ET.SubElement(c_postal_addr, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}CityName')
    c_city.text = str(customer_city)
    c_country = ET.SubElement(c_postal_addr, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}Country')
    c_c_code = ET.SubElement(c_country, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}IdentificationCode')
    c_c_code.text = str(partner.get('drzava', 'SI')) or 'SI'
    
    customer_vat = str(partner.get('davcna_stevilka', '')).strip()
    if customer_vat:
        c_vat_clean = re.sub(r'[^0-9]', '', customer_vat)
        c_vat_formatted = f"SI{c_vat_clean}" if partner.get('zavezanec_za_ddv') else c_vat_clean
        
        c_party_tax = ET.SubElement(c_party, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}PartyTaxScheme')
        c_company_id = ET.SubElement(c_party_tax, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}CompanyID')
        c_company_id.text = c_vat_formatted
        c_tax_scheme = ET.SubElement(c_party_tax, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}TaxScheme')
        c_tax_id = ET.SubElement(c_tax_scheme, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
        c_tax_id.text = 'VAT'
        
    c_party_legal = ET.SubElement(c_party, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}PartyLegalEntity')
    c_reg_name = ET.SubElement(c_party_legal, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}RegistrationName')
    c_reg_name.text = str(partner.get('naziv', ''))
    
    pm = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}PaymentMeans')
    pm_code = ET.SubElement(pm, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}PaymentMeansCode')
    pm_code.text = '30'
    
    p_id = ET.SubElement(pm, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}PaymentID')
    p_id.text = str(inv.get('sklic', '')) or f"SI00 {inv.get('stevilka')}"
    
    if company.get('trr'):
        payee_acc = ET.SubElement(pm, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}PayeeFinancialAccount')
        acc_id = ET.SubElement(payee_acc, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
        acc_id.text = re.sub(r'[^a-zA-Z0-9]', '', str(company.get('trr', '')))
        
        if company.get('banka'):
            branch = ET.SubElement(payee_acc, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}FinancialInstitutionBranch')
            branch_name = ET.SubElement(branch, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}Name')
            branch_name.text = str(company.get('banka'))
            
    vat_groups = {}
    for item in items:
        rate = item.get('stopnja_ddv', 22.0)
        qty = item.get('kolicina', 1.0)
        price = item.get('cena_enote', 0.0)
        discount = item.get('popust', 0.0)
        
        line_base = qty * price * (1 - discount / 100)
        line_vat = line_base * (rate / 100)
        
        if rate not in vat_groups:
            vat_groups[rate] = {'base': 0.0, 'vat': 0.0}
        vat_groups[rate]['base'] += line_base
        vat_groups[rate]['vat'] += line_vat

    total_vat = sum(g['vat'] for g in vat_groups.values())
    
    tax_total = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}TaxTotal')
    t_amount = ET.SubElement(tax_total, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}TaxAmount')
    t_amount.set('currencyID', 'EUR')
    t_amount.text = f"{total_vat:.2f}"
    
    for rate, g in vat_groups.items():
        subtotal = ET.SubElement(tax_total, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}TaxSubtotal')
        taxable_amt = ET.SubElement(subtotal, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}TaxableAmount')
        taxable_amt.set('currencyID', 'EUR')
        taxable_amt.text = f"{g['base']:.2f}"
        
        sub_tax_amt = ET.SubElement(subtotal, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}TaxAmount')
        sub_tax_amt.set('currencyID', 'EUR')
        sub_tax_amt.text = f"{g['vat']:.2f}"
        
        tax_category = ET.SubElement(subtotal, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}TaxCategory')
        tc_id = ET.SubElement(tax_category, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
        tc_id.text = 'S'
        tc_percent = ET.SubElement(tax_category, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}Percent')
        tc_percent.text = f"{rate:.1f}"
        
        tc_scheme = ET.SubElement(tax_category, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}TaxScheme')
        tcs_id = ET.SubElement(tc_scheme, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
        tcs_id.text = 'VAT'
        
    net_total = sum(g['base'] for g in vat_groups.values())
    gross_total = net_total + total_vat
    
    monetary_total = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}LegalMonetaryTotal')
    
    line_ext = ET.SubElement(monetary_total, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}LineExtensionAmount')
    line_ext.set('currencyID', 'EUR')
    line_ext.text = f"{net_total:.2f}"
    
    tax_excl = ET.SubElement(monetary_total, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}TaxExclusiveAmount')
    tax_excl.set('currencyID', 'EUR')
    tax_excl.text = f"{net_total:.2f}"
    
    tax_incl = ET.SubElement(monetary_total, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}TaxInclusiveAmount')
    tax_incl.set('currencyID', 'EUR')
    tax_incl.text = f"{gross_total:.2f}"
    
    payable = ET.SubElement(monetary_total, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}PayableAmount')
    payable.set('currencyID', 'EUR')
    payable.text = f"{gross_total:.2f}"
    
    for idx, item in enumerate(items, 1):
        line = ET.SubElement(root, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}InvoiceLine')
        
        line_id = ET.SubElement(line, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
        line_id.text = str(idx)
        
        qty = item.get('kolicina', 1.0)
        invoiced_qty = ET.SubElement(line, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}InvoicedQuantity')
        invoiced_qty.set('unitCode', 'H87')
        invoiced_qty.text = f"{qty:.3f}"
        
        price = item.get('cena_enote', 0.0)
        discount = item.get('popust', 0.0)
        line_base = qty * price * (1 - discount / 100)
        
        line_ext_amt = ET.SubElement(line, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}LineExtensionAmount')
        line_ext_amt.set('currencyID', 'EUR')
        line_ext_amt.text = f"{line_base:.2f}"
        
        l_item = ET.SubElement(line, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}Item')
        l_item_name = ET.SubElement(l_item, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}Name')
        l_item_name.text = str(item.get('opis', ''))
        
        class_tax = ET.SubElement(l_item, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}ClassifiedTaxCategory')
        ct_id = ET.SubElement(class_tax, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
        ct_id.text = 'S'
        ct_pct = ET.SubElement(class_tax, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}Percent')
        ct_pct.text = f"{item.get('stopnja_ddv', 22.0):.1f}"
        
        ct_scheme = ET.SubElement(class_tax, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}TaxScheme')
        cts_id = ET.SubElement(ct_scheme, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ID')
        cts_id.text = 'VAT'
        
        l_price = ET.SubElement(line, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}Price')
        l_price_amt = ET.SubElement(l_price, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}PriceAmount')
        l_price_amt.set('currencyID', 'EUR')
        l_price_amt.text = f"{price:.4f}"
        
        if discount > 0:
            allowance = ET.SubElement(line, '{urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2}AllowanceCharge')
            chg_indicator = ET.SubElement(allowance, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}ChargeIndicator')
            chg_indicator.text = 'false'
            
            allowance_amt = ET.SubElement(allowance, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}Amount')
            allowance_amt.set('currencyID', 'EUR')
            allowance_amt.text = f"{(qty * price * discount / 100):.2f}"
            
            base_amt = ET.SubElement(allowance, '{urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2}BaseAmount')
            base_amt.set('currencyID', 'EUR')
            base_amt.text = f"{(qty * price):.2f}"
            
    xml_str = ET.tostring(root, encoding='utf-8')
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + xml_str

@app.get("/api/dokumenti/eslog/{id}")
def get_eslog_xml(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM dokumenti WHERE id = ?", (id,))
    inv = cursor.fetchone()
    if not inv:
        conn.close()
        raise HTTPException(status_code=404, detail="Račun ni najden")
        
    cursor.execute("SELECT * FROM partnerji WHERE id = ?", (inv['partner_id'],))
    partner = cursor.fetchone()
    if not partner:
        partner = {"naziv": "Neznan partner", "ulica": "", "postna_stevilka": "", "kraj": "", "drzava": "Slovenija", "davcna_stevilka": "", "zavezanec_za_ddv": 0, "trr": ""}
        
    cursor.execute("SELECT * FROM dokumenti_postavke WHERE dokument_id = ?", (id,))
    items = [dict(r) for r in cursor.fetchall()]
    
    cursor.execute("SELECT * FROM nastavitve WHERE id = 1")
    company = cursor.fetchone()
    conn.close()
    
    xml_content = generate_eslog_xml(dict(inv), dict(company), dict(partner), items)
    
    filename = f"eslog_{inv['stevilka']}.xml"
    return Response(content=xml_content, media_type="application/xml", headers={
        "Content-Disposition": f"attachment; filename={filename}"
    })

@app.get("/api/dokumenti/{tip}")

def get_dokumenti(tip: str):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT d.*, p.naziv as partner_naziv,
        (SELECT EXISTS(SELECT 1 FROM priloge WHERE parent_type = 'dokumenti' AND parent_id = d.id)) as ima_prilogo,
        (SELECT MAX(poslano_at) FROM email_log WHERE dokument_id = d.id AND tip_dokumenta != 'opomin' AND status = 'success') as zadnje_poslano,
        (SELECT MAX(poslano_at) FROM email_log WHERE dokument_id = d.id AND tip_dokumenta = 'opomin' AND status = 'success') as zadnji_opomin,
        IFNULL((SELECT SUM(znesek) FROM placila_povezave WHERE dokument_id = d.id), 0) as placano_znesek
        FROM dokumenti d
        LEFT JOIN partnerji p ON d.partner_id = p.id
        WHERE d.tip = ? ORDER BY d.id DESC
    """, (tip,))
    rows = cursor.fetchall()
    conn.close()
    
    result = []
    for r in rows:
        d = dict(r)
        manual_sum = get_sum_delna_placila(d.get('delna_placila'))
        d['placano_znesek'] = round(max(d['placano_znesek'] or 0.0, d.get('delno_placano_znesek') or 0.0) + manual_sum, 2)
        result.append(d)
    return result

@app.get("/api/dokumenti/detajl/{id}")
def get_dokument_detajl(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT d.*, p.naziv as partner_naziv, p.email as partner_email
        FROM dokumenti d
        LEFT JOIN partnerji p ON d.partner_id = p.id
        WHERE d.id = ?
    """, (id,))
    doc = cursor.fetchone()
    if not doc:
        conn.close()
        raise HTTPException(status_code=404, detail="Dokument ni najden")
    
    cursor.execute("SELECT * FROM dokumenti_postavke WHERE dokument_id = ?", (id,))
    items = cursor.fetchall()
    
    cursor.execute("SELECT MAX(poslano_at) FROM email_log WHERE dokument_id = ? AND status = 'success'", (id,))
    sent_row = cursor.fetchone()
    conn.close()
    
    res = dict(doc)
    res['postavke'] = [dict(i) for i in items]
    res['zadnje_poslano'] = sent_row[0] if sent_row else None
    return res

class KnjiziRequest(BaseModel):
    temeljnica_id: Optional[int] = None
    novi_naziv: Optional[str] = None
    ids: Optional[List[int]] = None

class BulkKnjizenjeRequest(BaseModel):
    ids: List[int]
    akcija: str # 'knjizi' ali 'razknjizi'
    module: Optional[str] = None # 'place', 'dokumenti', itd.
    temeljnica_id: Optional[int] = None
    novi_naziv: Optional[str] = None

@app.post("/api/dokumenti/{id}/knjizi")
def api_knjizi_dokument(id: int, req: Optional[KnjiziRequest] = None):
    tid = req.temeljnica_id if req else None
    naziv = req.novi_naziv if req else None
    return knjizenje.knjizi_dokument(id, tid, naziv)

@app.post("/api/dokumenti/{id}/razknjizi")
def api_razknjizi_dokument(id: int):
    return knjizenje.razknjizi_dokument(id)

@app.post("/api/knjizenje/bulk_knjizi")
def api_bulk_knjizi(req: BulkKnjizenjeRequest):
    uspesno = 0
    napake = []
    
    tid = req.temeljnica_id
    naziv = req.novi_naziv
    shared_tid = None
    
    for doc_id in req.ids:
        try:
            if req.akcija == 'knjizi':
                if tid == -1 or tid is None:
                    if shared_tid is None:
                        if req.module == 'place':
                            res = knjizenje.knjizi_placa(doc_id, None, naziv)
                        else:
                            res = knjizenje.knjizi_dokument(doc_id, None, naziv)
                        shared_tid = res.get('temeljnica_id')
                    else:
                        if req.module == 'place':
                            knjizenje.knjizi_placa(doc_id, shared_tid)
                        else:
                            knjizenje.knjizi_dokument(doc_id, shared_tid)
                else:
                    if req.module == 'place':
                        knjizenje.knjizi_placa(doc_id, tid)
                    else:
                        knjizenje.knjizi_dokument(doc_id, tid)
            elif req.akcija == 'razknjizi':
                if req.module == 'place':
                    knjizenje.razknjizi_placa(doc_id)
                else:
                    knjizenje.razknjizi_dokument(doc_id)
            uspesno += 1
        except Exception as e:
            napake.append(f"Napaka pri elementu {doc_id}: {str(e)}")
    
    return {"status": "success", "uspesno": uspesno, "napake": napake}

class TemeljnicaPostavkaIn(BaseModel):
    konto: str
    partner_id: Optional[int] = None
    opis: Optional[str] = ""
    datum_zapadlosti: Optional[str] = None
    znesek_v_breme: float = 0.0
    znesek_v_dobro: float = 0.0

class TemeljnicaIn(BaseModel):
    poslovno_leto: int
    vrsta: str
    stevilka: str
    datum: str
    opis: Optional[str] = ""
    postavke: List[TemeljnicaPostavkaIn]

@app.get("/api/temeljnice")
def get_temeljnice(leto: int = None):
    conn = database.get_db()
    cursor = conn.cursor()
    if leto:
        cursor.execute("SELECT t.*, (SELECT SUM(znesek_v_breme) FROM temeljnice_postavke WHERE temeljnica_id = t.id) as promet_breme, (SELECT SUM(znesek_v_dobro) FROM temeljnice_postavke WHERE temeljnica_id = t.id) as promet_dobro FROM temeljnice t WHERE t.poslovno_leto = ? ORDER BY t.datum DESC, t.id DESC", (leto,))
    else:
        cursor.execute("SELECT t.*, (SELECT SUM(znesek_v_breme) FROM temeljnice_postavke WHERE temeljnica_id = t.id) as promet_breme, (SELECT SUM(znesek_v_dobro) FROM temeljnice_postavke WHERE temeljnica_id = t.id) as promet_dobro FROM temeljnice t ORDER BY t.datum DESC, t.id DESC")
    rows = cursor.fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.get("/api/temeljnice/detajl/{id}")
def get_temeljnica_detajl(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM temeljnice WHERE id = ?", (id,))
    t = cursor.fetchone()
    if not t:
        conn.close()
        raise HTTPException(status_code=404, detail="Temeljnica ne obstaja")
    cursor.execute("SELECT p.*, part.naziv as partner_naziv FROM temeljnice_postavke p LEFT JOIN partnerji part ON p.partner_id = part.id WHERE p.temeljnica_id = ?", (id,))
    postavke = cursor.fetchall()
    conn.close()
    res = dict(t)
    res['postavke'] = [dict(p) for p in postavke]
    return res

@app.post("/api/temeljnice")
def create_temeljnica(data: TemeljnicaIn):
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO temeljnice (poslovno_leto, vrsta, stevilka, datum, opis, zaklenjeno)
            VALUES (?, ?, ?, ?, ?, 0)
        """, (data.poslovno_leto, data.vrsta, data.stevilka, data.datum, data.opis))
        tid = cursor.lastrowid
        
        for p in data.postavke:
            cursor.execute("""
                INSERT INTO temeljnice_postavke (temeljnica_id, konto, partner_id, opis, datum_zapadlosti, znesek_v_breme, znesek_v_dobro)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (tid, p.konto, p.partner_id, p.opis, p.datum_zapadlosti, p.znesek_v_breme, p.znesek_v_dobro))
            
        conn.commit()
        return {"status": "success", "id": tid}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@app.delete("/api/temeljnice/{id}")
def delete_temeljnica(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT zaklenjeno, dokument_id FROM temeljnice WHERE id = ?", (id,))
        row = cursor.fetchone()
        if not row: raise HTTPException(status_code=404, detail="Temeljnica ne obstaja.")
        
        # Ce je temeljnica avtomatsko generirana iz dokumenta, morda ne pustimo brisanja?
        # Zaenkrat pustimo, vendar moramo v tem primeru dokument oznaciti kot neknjizen.
        if row['dokument_id']:
            # To je sicer bolj kompleksno, ker ena temeljnica lahko vsebuje vec dokumentov
            # ampak nase avtomatsko knjizenje trenutno dela 1:1 ali N:1.
            # Za varnost raje uporabimo razknjizi_vse logiko v knjizenje.py
            pass

        cursor.execute("DELETE FROM temeljnice_postavke WHERE temeljnica_id = ?", (id,))
        cursor.execute("DELETE FROM temeljnice WHERE id = ?", (id,))
        conn.commit()
        return {"status": "success"}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

def calculate_aop(cursor, leto, aop_code, cache, shema_dict, visited=None):
    if aop_code in cache:
        return cache[aop_code]
    
    if visited is None:
        visited = set()
    
    if aop_code in visited:
        return 0.0, {} # Circular reference - stop recursion
    
    visited.add(aop_code)
    
    row = shema_dict.get(aop_code)
    if not row:
        return 0.0, {}
    
    formula = row['formula']
    if not formula:
        return 0.0, {}
    
    total = 0.0
    breakdown = {} # { konto_prefix: value }
    
    # Split by + and - but keep the signs
    tokens = re.findall(r'[+-]?[^+-]+', formula)
    
    for token in tokens:
        token = token.strip()
        if not token: continue
        
        sign = 1.0
        if token.startswith('-'):
            sign = -1.0
            token = token[1:].strip()
        elif token.startswith('+'):
            token = token[1:].strip()
        
        if not token: continue
        
        if token.startswith('@'):
            # Reference to another AOP
            ref_aop = token[1:].strip()
            # Pass a COPY of visited to allow siblings to visit the same nodes
            ref_val, ref_breakdown = calculate_aop(cursor, leto, ref_aop, cache, shema_dict, visited.copy())
            total += sign * ref_val
            # Merge breakdown
            for k, v in ref_breakdown.items():
                breakdown[k] = breakdown.get(k, 0.0) + (sign * v)
        else:
            # Account number prefix
            konto_prefix = token
            cursor.execute("""
                SELECT p.konto, SUM(znesek_v_breme) as b, SUM(znesek_v_dobro) as d 
                FROM temeljnice_postavke p
                JOIN temeljnice t ON p.temeljnica_id = t.id
                WHERE t.poslovno_leto = ? AND p.konto LIKE ?
                GROUP BY p.konto
            """, (leto, f"{konto_prefix}%"))
            rows = cursor.fetchall()
            
            for r in rows:
                konto_full = r['konto']
                b = r['b'] or 0.0
                d = r['d'] or 0.0
                
                # Heuristic for active/passive accounts based on first digit of the prefix
                if konto_prefix[0] in ['0', '1', '4', '5', '6', '8']:
                    val = b - d
                else:
                    val = d - b
                
                total += sign * val
                breakdown[konto_full] = breakdown.get(konto_full, 0.0) + (sign * val)
            
    cache[aop_code] = (total, breakdown)
    return total, breakdown

@app.get("/api/reports/statement")
def get_statement(vrsta: str, leto: int):
    conn = database.get_db()
    cursor = conn.cursor()
    
    try:
        # Load kontni nacrt for names
        cursor.execute("SELECT stevilka, naziv FROM kontni_nacrt")
        konti_dict = {row['stevilka']: row['naziv'] for row in cursor.fetchall()}
        
        # Load all AOPs to handle cross-statement references
        cursor.execute("SELECT * FROM ajpes_shema")
        all_rows = cursor.fetchall()
        all_shema_dict = {row['oznaka_aop']: dict(row) for row in all_rows}
        
        # Filter rows for the requested report
        target_rows = [row for row in all_rows if row['vrsta_izkaza'] == vrsta]
        
        cache = {}
        results = []
        for row in target_rows:
            aop_code = row['oznaka_aop']
            val, breakdown = calculate_aop(cursor, leto, aop_code, cache, all_shema_dict)
            
            # Convert breakdown dict to list of objects with names
            konti_list = []
            # Filter out zero values to keep it clean
            for k, v in breakdown.items():
                if abs(v) > 0.001:
                    konti_list.append({
                        "konto": k,
                        "naziv": konti_dict.get(k, "Neznan konto"),
                        "vrednost": round(v, 2)
                    })
            # Sort by account number
            konti_list.sort(key=lambda x: x['konto'])
            
            results.append({
                "aop": aop_code,
                "naziv": row['naziv'],
                "vrednost": round(val, 2),
                "konti": konti_list
            })
        
        return results
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@app.get("/api/reports/konto_kartica")
def get_konto_kartica(konto: str, leto: int):
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        # Iščemo po celotnem kontu ali po prefixu
        cursor.execute("""
            SELECT p.*, t.stevilka as temeljnica_stevilka, t.datum, t.vrsta as temeljnica_vrsta,
                   par.naziv as partner_naziv
            FROM temeljnice_postavke p
            JOIN temeljnice t ON p.temeljnica_id = t.id
            LEFT JOIN partnerji par ON p.partner_id = par.id
            WHERE t.poslovno_leto = ? AND p.konto LIKE ?
            ORDER BY t.datum ASC, t.stevilka ASC, p.id ASC
        """, (leto, f"{konto}%"))
        rows = cursor.fetchall()
        return [dict(row) for row in rows]
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

@app.post("/api/dokumenti")
def create_dokument(doc: Dokument):
    conn = database.get_db()
    cursor = conn.cursor()
    
    # Samodejno oštevilčevanje, če številka ni podana
    stevilka = doc.stevilka
    interna_st = doc.interna_stevilka
    
    if not stevilka or stevilka == "":
        cursor.execute("SELECT stevilka FROM dokumenti WHERE tip = ? AND poslovno_leto = ? AND stevilka LIKE '%-%'", (doc.tip, doc.poslovno_leto))
        rows = cursor.fetchall()
        
        max_num = 0
        for r in rows:
            st = r['stevilka']
            try:
                parts = st.split('-')
                if len(parts) == 2:
                    if parts[0].isdigit() and len(parts[0]) <= 4 and int(parts[0]) != doc.poslovno_leto:
                        num = int(parts[0])
                    else:
                        num = int(parts[1])
                    if num > max_num:
                        max_num = num
            except: pass
                
        next_num = max_num + 1
        stevilka = f"{next_num:03d}-{doc.poslovno_leto}"

    # Posebna logika za interna_stevilka pri prejetih računih in prejetih ponudbah
    if doc.tip in ['prejeti_racuni', 'prejete_ponudbe'] and (not interna_st or interna_st == ""):
        cursor.execute("SELECT interna_stevilka FROM dokumenti WHERE tip = ? AND poslovno_leto = ? AND interna_stevilka LIKE '%-%'", (doc.tip, doc.poslovno_leto))
        rows = cursor.fetchall()
        max_int = 0
        for r in rows:
            st = r['interna_stevilka']
            if not st: continue
            try:
                parts = st.split('-')
                if len(parts) == 2:
                    num = int(parts[0]) if parts[0].isdigit() and int(parts[0]) != doc.poslovno_leto else int(parts[1])
                    if num > max_int: max_int = num
            except: pass
        next_int = max_int + 1
        interna_st = f"{next_int:03d}-{doc.poslovno_leto}"
    elif not interna_st or interna_st == "":
        interna_st = stevilka
    
    cursor.execute("""
        INSERT INTO dokumenti (poslovno_leto, tip, stevilka, partner_id, datum_izdaje, datum_zapadlosti, znesek_brez_ddv, znesek_ddv, znesek_skupaj, datum_storitve_od, datum_storitve_do, status, datum_placila, nacin_placila, zakljucno_besedilo, noga_dokumenta, opombe, valuta, tecaj, znesek_v_valuti, vkljuci_placilo, odstotek_placila, interna_stevilka, sklic, kompenzacija_doc_id, delno_placano_znesek, delna_placila, stotinska_izravnava, samoobdavcitev, stopnja_ddv_samo)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (doc.poslovno_leto, doc.tip, stevilka, doc.partner_id, doc.datum_izdaje, doc.datum_zapadlosti, doc.znesek_brez_ddv, doc.znesek_ddv, doc.znesek_skupaj, doc.datum_storitve_od, doc.datum_storitve_do, doc.status, doc.datum_placila, doc.nacin_placila, doc.zakljucno_besedilo, doc.noga_dokumenta, doc.opombe, doc.valuta, doc.tecaj, doc.znesek_v_valuti, 1 if doc.vkljuci_placilo else 0, doc.odstotek_placila, interna_st, doc.sklic, doc.kompenzacija_doc_id, doc.delno_placano_znesek, doc.delna_placila, doc.stotinska_izravnava, 1 if doc.samoobdavcitev else 0, doc.stopnja_ddv_samo or 22.0))
    
    doc_id = cursor.lastrowid
    for p in doc.postavke:
        cursor.execute("""
            INSERT INTO dokumenti_postavke (dokument_id, artikel_id, opis, kolicina, cena_enote, stopnja_ddv, znesek_skupaj, konto, popust, enota_mere)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (doc_id, p.artikel_id, p.opis, p.kolicina, p.cena_enote, p.stopnja_ddv, p.znesek_skupaj, p.konto, p.popust, p.enota_mere))
    
    # Posodobi zalogo (takoj ob shranjevanju)
    knjizenje.posodobi_zalogo_iz_dokumenta(cursor, doc_id)
    
    conn.commit()
    
    # Samodejno generiranje PDF za izdane dokumente
    if doc.tip in ['izdani_racuni', 'ponudbe', 'dobropisi']:
        try:
            ustvari_in_pripni_pdf(doc_id)
        except Exception as e:
            print(f"Napaka pri generiranju PDF: {e}")

    conn.close()
    return {"status": "success", "id": doc_id, "stevilka": stevilka}

@app.put("/api/dokumenti/{id}")
def update_dokument(id: int, doc: Dokument):
    conn = database.get_db()
    cursor = conn.cursor()
    # Brisanje starih postavk
    cursor.execute("DELETE FROM dokumenti_postavke WHERE dokument_id = ?", (id,))
    
    if not doc.stevilka:
        cursor.execute("SELECT stevilka FROM dokumenti WHERE id = ?", (id,))
        row = cursor.fetchone()
        if row: doc.stevilka = row['stevilka']
    
    # Posodobitev glave
    cursor.execute("""
        UPDATE dokumenti SET 
            poslovno_leto=?, tip=?, stevilka=?, partner_id=?, datum_izdaje=?, datum_zapadlosti=?, 
            znesek_brez_ddv=?, znesek_ddv=?, znesek_skupaj=?, datum_storitve_od=?, datum_storitve_do=?, 
            status=?, datum_placila=?, nacin_placila=?, zakljucno_besedilo=?, noga_dokumenta=?, opombe=?,
            valuta=?, tecaj=?, znesek_v_valuti=?, vkljuci_placilo=?, odstotek_placila=?, interna_stevilka=?, sklic=?,
            kompenzacija_doc_id=?, delno_placano_znesek=?, delna_placila=?, stotinska_izravnava=?,
            samoobdavcitev=?, stopnja_ddv_samo=?
        WHERE id = ?
    """, (doc.poslovno_leto, doc.tip, doc.stevilka, doc.partner_id, doc.datum_izdaje, doc.datum_zapadlosti, 
          doc.znesek_brez_ddv, doc.znesek_ddv, doc.znesek_skupaj, doc.datum_storitve_od, doc.datum_storitve_do, 
          doc.status, doc.datum_placila, doc.nacin_placila, doc.zakljucno_besedilo, doc.noga_dokumenta, doc.opombe,
          doc.valuta, doc.tecaj, doc.znesek_v_valuti, 1 if doc.vkljuci_placilo else 0, doc.odstotek_placila, doc.interna_stevilka, doc.sklic,
          doc.kompenzacija_doc_id, doc.delno_placano_znesek, doc.delna_placila, doc.stotinska_izravnava,
          1 if doc.samoobdavcitev else 0, doc.stopnja_ddv_samo or 22.0, id))
    
    # Vstavljanje novih postavk
    for p in doc.postavke:
        cursor.execute("""
            INSERT INTO dokumenti_postavke (dokument_id, artikel_id, opis, kolicina, cena_enote, stopnja_ddv, znesek_skupaj, konto, popust, enota_mere)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (id, p.artikel_id, p.opis, p.kolicina, p.cena_enote, p.stopnja_ddv, p.znesek_skupaj, p.konto, p.popust, p.enota_mere))
    
    # Posodobi zalogo (takoj ob shranjevanju)
    knjizenje.posodobi_zalogo_iz_dokumenta(cursor, id)

    conn.commit()
    
    # Samodejno generiranje PDF za izdane dokumente
    if doc.tip in ['izdani_racuni', 'ponudbe', 'dobropisi']:
        try:
            ustvari_in_pripni_pdf(id)
        except Exception as e:
            print(f"Napaka pri generiranju PDF: {e}")

    conn.close()
    return {"status": "success", "id": id}

# --- BANČNI IZPISKI ---
class IzpisekPostavka(BaseModel):
    id: Optional[int] = None
    tip_prometa: str
    partner_id: Optional[int] = None
    namen: str
    znesek: float
    koda_namena: Optional[str] = ""
    konto: Optional[str] = ""
    manualna_likvidacija: bool = False

class Izpisek(BaseModel):
    id: Optional[int] = None
    datum: str
    stevilka_izpiska: str
    zacetno_stanje: float
    koncno_stanje: float
    kontrolna_vsota: float
    postavke: List[IzpisekPostavka]

@app.get("/api/izpiski")
def get_izpiski():
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT ig.*, 
        (SELECT SUM(znesek) FROM izpiski_postavke WHERE izpisek_id = ig.id AND tip_prometa = 'dobro') as vsota_prilivov,
        (SELECT SUM(znesek) FROM izpiski_postavke WHERE izpisek_id = ig.id AND tip_prometa = 'breme') as vsota_odlivov,
        (SELECT EXISTS(SELECT 1 FROM priloge WHERE parent_type = 'izpiski' AND parent_id = ig.id)) as ima_prilogo
        FROM izpiski_glava ig ORDER BY datum DESC, CAST(stevilka_izpiska AS INTEGER) DESC
    """)
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

@app.get("/api/izpiski/detajl/{id}")
def get_izpisek_detajl(id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM izpiski_glava WHERE id = ?", (id,))
    glava = cursor.fetchone()
    
    cursor.execute("""
        SELECT p.*, part.naziv as partner_naziv,
               (SELECT COUNT(*) FROM placila_povezave WHERE izpisek_postavka_id = p.id) as st_povezav
        FROM izpiski_postavke p 
        LEFT JOIN partnerji part ON p.partner_id = part.id
        WHERE p.izpisek_id = ?
    """, (id,))
    postavke = cursor.fetchall()
    conn.close()
    
    res = dict(glava)
    res['postavke'] = [dict(p) for p in postavke]
    return res

@app.delete("/api/izpiski/{id}")
def delete_izpisek(id: int, force: bool = False):
    try:
        conn = database.get_db()
        cursor = conn.cursor()
        # Faza 2: Preverjanje hramba roka (5 let za bančne izpiske)
        if not force:
            cursor.execute("SELECT datum FROM izpiski_glava WHERE id = ?", (id,))
            izp_row = cursor.fetchone()
            if izp_row:
                h = _preveri_hrambo(izp_row['datum'] or '', 'izpisek')
                if not h['dovoljeno']:
                    conn.close()
                    return {"status": "warning", "hramba_do": h['hramba_do'],
                            "let": h['let'], "message": h['message']}
        # Obstoječa logika brisanja — nedotaknjena
        cursor.execute("DELETE FROM izpiski_postavke WHERE izpisek_id = ?", (id,))
        cursor.execute("DELETE FROM izpiski_glava WHERE id = ?", (id,))
        conn.commit()
        conn.close()
        return {"status": "success"}
    except Exception as e:
        if 'conn' in locals(): conn.close()
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/izpiski")
def create_izpisek(izpisek: Izpisek):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO izpiski_glava (datum, stevilka_izpiska, zacetno_stanje, koncno_stanje, kontrolna_vsota)
        VALUES (?, ?, ?, ?, ?)
    """, (izpisek.datum, izpisek.stevilka_izpiska, izpisek.zacetno_stanje, izpisek.koncno_stanje, izpisek.kontrolna_vsota))
    
    izp_id = cursor.lastrowid
    for p in izpisek.postavke:
        cursor.execute("""
            INSERT INTO izpiski_postavke (izpisek_id, tip_prometa, partner_id, namen, znesek, koda_namena, konto, manualna_likvidacija)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (izp_id, p.tip_prometa, p.partner_id, p.namen, p.znesek, p.koda_namena, p.konto, 1 if p.manualna_likvidacija else 0))
    
    conn.commit()
    conn.close()
    return {"status": "success", "id": izp_id}

@app.put("/api/izpiski/{id}")
def update_izpisek(id: int, izpisek: Izpisek):
    conn = database.get_db()
    cursor = conn.cursor()
    
    # 1. Pridobimo trenutne ID-je postavk v bazi
    cursor.execute("SELECT id FROM izpiski_postavke WHERE izpisek_id = ?", (id,))
    existing_ids = {row['id'] for row in cursor.fetchall()}
    
    # 2. Seznam ID-jev, ki jih želimo ohraniti (so v payloadu)
    new_items_with_ids = [p for p in izpisek.postavke if p.id is not None]
    new_ids = {p.id for p in new_items_with_ids}
    
    # 3. Izbrišemo tiste, ki jih ni več v payloadu
    to_delete = existing_ids - new_ids
    for del_id in to_delete:
        cursor.execute("DELETE FROM izpiski_postavke WHERE id = ?", (del_id,))
        # Opcijsko: izbrišemo tudi likvidacije za te postavke
        cursor.execute("DELETE FROM placila_povezave WHERE izpisek_postavka_id = ?", (del_id,))

    # 4. Posodobimo glavo
    cursor.execute("""
        UPDATE izpiski_glava SET datum=?, stevilka_izpiska=?, zacetno_stanje=?, koncno_stanje=?, kontrolna_vsota=?
        WHERE id = ?
    """, (izpisek.datum, izpisek.stevilka_izpiska, izpisek.zacetno_stanje, izpisek.koncno_stanje, izpisek.kontrolna_vsota, id))
    
    # 5. Posodobimo obstoječe ali vstavimo nove postavke
    result_ids = []
    for p in izpisek.postavke:
        if p.id and p.id in existing_ids:
            # UPDATE
            cursor.execute("""
                UPDATE izpiski_postavke SET 
                    tip_prometa=?, partner_id=?, namen=?, znesek=?, koda_namena=?, konto=?, manualna_likvidacija=?
                WHERE id = ?
            """, (p.tip_prometa, p.partner_id, p.namen, p.znesek, p.koda_namena, p.konto, 1 if p.manualna_likvidacija else 0, p.id))
            result_ids.append(p.id)
        else:
            # INSERT
            cursor.execute("""
                INSERT INTO izpiski_postavke (izpisek_id, tip_prometa, partner_id, namen, znesek, koda_namena, konto, manualna_likvidacija)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (id, p.tip_prometa, p.partner_id, p.namen, p.znesek, p.koda_namena, p.konto, 1 if p.manualna_likvidacija else 0))
            result_ids.append(cursor.lastrowid)
    
    conn.commit()
    conn.close()
    return {"status": "success", "postavke_ids": result_ids}

@app.post("/api/izpiski/{id}/knjizi")
def api_knjizi_izpisek(id: int, req: Optional[KnjiziRequest] = None):
    tid = req.temeljnica_id if req else None
    naziv = req.novi_naziv if req else None
    return knjizenje.knjizi_izpisek(id, tid, naziv)

@app.post("/api/izpiski/{id}/razknjizi")
def api_razknjizi_izpisek(id: int):
    return knjizenje.razknjizi_izpisek(id)

def extract_data_from_sepa_xml(content, filename=None):
    """Parses ISO 20022 Camt.053 SEPA XML bank statement"""
    root = ET.fromstring(content)
    # Handle namespaces dynamically
    ns_match = re.match(r'\{(.*)\}', root.tag)
    ns_uri = ns_match.group(1) if ns_match else ""
    ns = {'n': ns_uri} if ns_uri else {}
    
    def q(path):
        """Helper to prefix path with namespace if present"""
        if not ns_uri: return path.replace('n:', '')
        return path
        
    def find_val(el, path):
        found = el.find(q(path), ns)
        return found.text if found is not None else ""

    data = {"transactions": []}
    
    stmt = root.find(".//" + q("n:Stmt"), ns)
    if stmt is None: return None # Not a valid statement
    
    # Statement Metadata
    stmt_id = find_val(stmt, "n:Id")
    seq_nb = find_val(stmt, "n:LglSeqNb") or find_val(stmt, "n:ElctrncSeqNb")
    
    final_num = seq_nb if seq_nb else stmt_id
    
    # Fallback to filename if ID is too long/technical or unknown
    if filename and (not final_num or len(final_num) > 10 or final_num == "UNKNOWN"):
        num_match = re.search(r'^(\d+)', filename)
        if num_match: final_num = num_match.group(1)
        
    data['statement_number'] = final_num
    
    # Balances and Date
    data['statement_date'] = ""
    for bal in stmt.findall(q("n:Bal"), ns):
        tp_node = bal.find(q("n:Tp/n:CdOrPrtry/n:Cd"), ns)
        amt = find_val(bal, "n:Amt")
        dt_val = find_val(bal, "n:Dt/n:Dt") or find_val(bal, "n:Dt/n:DtTm")
        
        if tp_node is not None and amt:
            tp = tp_node.text
            if tp == 'OPBD': data['opening_balance'] = float(amt)
            if tp == 'CLBD': 
                data['closing_balance'] = float(amt)
                if dt_val: data['statement_date'] = dt_val[:10]

    if not data['statement_date']:
        cre_date = find_val(stmt, "n:CreDtTm")
        data['statement_date'] = cre_date[:10] if cre_date else ""
            
    # Transactions (Entries)
    for ntry in stmt.findall(q("n:Ntry"), ns):
        val = find_val(ntry, "n:Amt")
        if not val: continue
        amt = float(val)
        if amt == 0: continue
        
        ind = find_val(ntry, "n:CdtDbtInd")
        tp = "dobro" if ind == "CRDT" else "breme"
        
        # Details
        tx_dtls = ntry.find(q("n:NtryDtls/n:TxDtls"), ns)
        desc = ""
        partner = "Neznan"
        
        if tx_dtls is not None:
            desc = find_val(tx_dtls, "n:RmtInf/n:Ustrd")
            # Partner depends on direction
            rltd = tx_dtls.find(q("n:RltdPties"), ns)
            if rltd is not None:
                p_path = q("n:Dbtr/n:Nm") if ind == "CRDT" else q("n:Cdtr/n:Nm")
                p_node = rltd.find(p_path, ns)
                if p_node is not None: partner = p_node.text

        data['transactions'].append({
            'amount': amt,
            'type': tp,
            'code': "PMNT",
            'description': desc,
            'partner': partner,
            'raw_description': desc
        })
        
    return data

def _enrich_izpisek_data(raw_data):
    """Common logic for partner matching and enrichment for all statement formats"""
    postavke = []
    partner_names = []
    
    conn = database.get_db()
    cursor = conn.cursor()
    
    def get_core_name(name):
        if not name: return ""
        cleaned = name.upper().replace(",", " ").replace(".", " ").replace("-", " ")
        suffixes = ["D O O", "S P", "D D", "D N O", "K D", "Z O O", "V D"]
        for s in suffixes:
            cleaned = cleaned.replace(f" {s} ", " ")
            if cleaned.endswith(f" {s}"): cleaned = cleaned[:-len(s)-1]
            if cleaned.startswith(f"{s} "): cleaned = cleaned[len(s)+1:]
        parts = [p.strip() for p in cleaned.split() if len(p.strip()) > 2]
        return parts[0] if parts else cleaned.strip()

    cursor.execute("SELECT id, naziv, drzava FROM partnerji")
    all_partners = [{"id": r["id"], "naziv": r["naziv"], "drzava": r["drzava"], "core": get_core_name(r["naziv"])} for r in cursor.fetchall()]
    
    for tx in raw_data['transactions']:
        partner_id = None
        search_text = f"{(tx.get('partner') or '').upper()} {(tx.get('description') or '').upper()}"
        matched_naziv = ""
        matched_drzava = ""
        for p in all_partners:
            if p["core"] and p["core"] in search_text:
                partner_id = p["id"]
                matched_naziv = p["naziv"].upper()
                matched_drzava = p.get("drzava") or ""
                break
        
        # Predlagaj konto glede na tip
        partner_name = tx.get('partner') or ''
        partner_upper = partner_name.upper()
        
        # Check if NLB / bank fee
        is_nlb = "NOVA LJUBLJANSKA BANKA" in partner_upper or "NLB" in partner_upper or "PROVIZIJA" in search_text or "NADOMESTILO" in search_text
        
        # Check if foreign (Tujina)
        import re
        tuj_regex = r'\b(GMBH|INC|LTD|LIMITED|LLC|AG|SA|SPA|BV|NV|SRL|PLC|AB|OY|AS|APS)\b'
        is_tujina = bool(re.search(tuj_regex, partner_upper)) or bool(re.search(tuj_regex, matched_naziv))
        
        if matched_drzava and matched_drzava.strip().lower() not in ["slovenija", "slovenia", "si"]:
            is_tujina = True
            
        konto = ""
        if is_nlb:
            konto = "419"
        elif tx['type'] == 'dobro':
            konto = "121" if is_tujina else "120"
        elif tx['type'] == 'breme':
            konto = "221" if is_tujina else "220"
        
        postavke.append({
            "tip_prometa": tx['type'],
            "partner_id": partner_id,
            "partner_naziv": tx.get('partner', 'Neznan'),
            "namen": tx.get('description', ''),
            "znesek": tx['amount'],
            "koda_namena": tx.get('code', 'PMNT'),
            "konto": konto
        })
        partner_names.append(tx.get('partner', 'Neznan'))
    
    conn.close()
    
    return {
        "datum": raw_data['statement_date'],
        "stevilka_izpiska": raw_data['statement_number'],
        "zacetno_stanje": raw_data.get('opening_balance', 0),
        "koncno_stanje": raw_data.get('closing_balance', 0),
        "kontrolna_vsota": sum([p['znesek'] * (1 if p['tip_prometa']=='dobro' else -1) for p in postavke]),
        "vsota_prilivov": sum([p['znesek'] for p in postavke if p['tip_prometa']=='dobro']),
        "vsota_odlivov": sum([p['znesek'] for p in postavke if p['tip_prometa']=='breme']),
        "postavke": postavke,
        "partner_names": partner_names
    }

@app.post("/api/izpiski/parse")
async def parse_izpisek(file: UploadFile = File(...)):
    try:
        content = await file.read()
        results = []
        
        files_to_process = []
        if file.filename.lower().endswith('.zip'):
            with zipfile.ZipFile(io.BytesIO(content)) as z:
                for name in z.namelist():
                    if name.lower().endswith(('.pdf', '.xml')):
                        files_to_process.append((name, z.read(name)))
        else:
            files_to_process.append((file.filename, content))
            
        for name, data in files_to_process:
            try:
                raw_data = None
                if name.lower().endswith('.pdf'):
                    # Temporary PDF file for parser
                    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
                        tmp.write(data)
                        tmp_path = tmp.name
                    raw_data = extract_data_from_pdf(tmp_path)
                    
                    # AI fallback if regex fails
                    if (not raw_data or not raw_data.get('transactions')) and invoice_ocr.ensure_ollama_running():
                        print(f"Regex parsing failed for {name}, trying AI fallback...")
                        try:
                            pdf_text = invoice_ocr.extract_text_from_pdf(data)
                            llama_data = invoice_ocr.parse_bank_statement_with_llama(pdf_text, name)
                            if llama_data and llama_data.get('transactions'):
                                raw_data = {
                                    'statement_date': llama_data.get('statement_date', datetime.now().strftime("%Y-%m-%d")),
                                    'statement_number': llama_data.get('statement_number', 'UNKNOWN'),
                                    'opening_balance': llama_data.get('opening_balance', 0.0),
                                    'closing_balance': llama_data.get('closing_balance', 0.0),
                                    'transactions': llama_data['transactions']
                                }
                                print(f"Llama3 successfully extracted {len(raw_data['transactions'])} transactions.")
                        except Exception as llama_err:
                            print(f"Llama fallback failed for {name}: {llama_err}")
                            
                    os.unlink(tmp_path)

                elif name.lower().endswith('.xml'):
                    raw_data = extract_data_from_sepa_xml(data, name)
                
                if raw_data:
                    # Shranimo v uploads za kasnejšo priponko
                    ext = name.split('.')[-1]
                    disk_filename = f"izpisek_{uuid.uuid4().hex}.{ext}"
                    with open(UPLOADS_DIR / disk_filename, "wb") as f:
                        f.write(data)
                        
                    enriched = _enrich_izpisek_data(raw_data)
                    # Add source filename for UI
                    enriched['source_file'] = name
                    enriched['disk_file'] = disk_filename
                    results.append(enriched)
            except Exception as e:
                print(f"Napaka pri obdelavi {name}: {e}")
                # Ne prekinemo celotnega uvoza, če ena datoteka spodleti

        return {"items": results, "count": len(results)}
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

def _parse_single_pdf_content(content):
    # Ta funkcija se zdaj ne uporablja več direktno v parse_izpisek, 
    # ampak jo pustimo za nazaj ali spremenimo v klic refaktorirane logike če je treba.
    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
        tmp.write(content)
        tmp_path = tmp.name
    try:
        raw_data = extract_data_from_pdf(tmp_path)
    finally:
        if os.path.exists(tmp_path): os.remove(tmp_path)

@app.post("/api/izpiski/bulk_potrdi")
async def izpiski_bulk_potrdi(request_data: dict):
    items = request_data.get("items", [])
    results = []
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        for data in items:
            cursor.execute("""
                INSERT INTO izpiski_glava (datum, stevilka_izpiska, zacetno_stanje, koncno_stanje, kontrolna_vsota)
                VALUES (?, ?, ?, ?, ?)
            """, (data['datum'], data['stevilka_izpiska'], data['zacetno_stanje'], data['koncno_stanje'], data.get('kontrolna_vsota', 0)))
            
            izp_id = cursor.lastrowid
            
            # Če imamo shranjeno datoteko, jo dodamo kot prilogo
            if data.get('disk_file'):
                cursor.execute("""
                    INSERT INTO priloge (parent_type, parent_id, filename, original_name)
                    VALUES (?, ?, ?, ?)
                """, ('izpiski', izp_id, data['disk_file'], data['source_file']))

            for p in data['postavke']:
                cursor.execute("""
                    INSERT INTO izpiski_postavke (izpisek_id, tip_prometa, partner_id, namen, znesek, koda_namena, konto)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (izp_id, p['tip_prometa'], p['partner_id'], p['namen'], p['znesek'], p['koda_namena'], p['konto']))
            results.append(izp_id)
        
        conn.commit()
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Bulk save error: {str(e)}")
    finally:
        conn.close()
    return {"status": "success", "count": len(results), "ids": results}

# --- PLAČE IN PRISPEVKI ---
class Placa(BaseModel):
    id: Optional[int] = None
    zaposleni_id: int
    mesec: str
    leto: int
    vrsta_zaposlitve: str # sp_100 (100%), sp_50 (50%), zaposlen
    bruto_placa: float
    neto_izplacilo: float = 0.0
    znesek_piz: float = 0.0
    znesek_zz: float = 0.0
    znesek_zap: float = 0.0
    znesek_starsevsko: float = 0.0
    znesek_ozp: float = 35.0
    znesek_do: float = 0.0
    znesek_akontacija_doh: float = 0.0
    potni_stroski: float = 0.0
    malica: float = 0.0
    st_malic: Optional[int] = None
    cena_malice: Optional[float] = 7.96
    st_dni_pot: Optional[int] = None
    km_enosmerno: Optional[float] = None
    cena_km: Optional[float] = 0.21
    znesek_skupaj: float = 0.0
    sklic: Optional[str] = ""
    zapadlost: Optional[str] = ""
    konto_prispevkov: Optional[str] = None
    placan: bool = False

@app.get("/api/place")
def get_place():
    conn = database.get_db()
    c = conn.cursor()
    c.execute("""
        SELECT p.*, z.ime_priimek as zaposleni_ime 
        FROM place p 
        LEFT JOIN zaposleni z ON p.zaposleni_id = z.id
        ORDER BY p.leto DESC, 
        CASE p.mesec 
            WHEN 'Januar' THEN 1 WHEN 'Februar' THEN 2 WHEN 'Marec' THEN 3 WHEN 'April' THEN 4 
            WHEN 'Maj' THEN 5 WHEN 'Junij' THEN 6 WHEN 'Julij' THEN 7 WHEN 'Avgust' THEN 8 
            WHEN 'September' THEN 9 WHEN 'Oktober' THEN 10 WHEN 'November' THEN 11 WHEN 'December' THEN 12
            ELSE 0 
        END DESC
    """)
    rows = c.fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.post("/api/place")
def create_placa(p: Placa):
    conn = database.get_db()
    c = conn.cursor()
    c.execute("""
        INSERT INTO place (zaposleni_id, mesec, leto, vrsta_zaposlitve, bruto_placa, neto_izplacilo, 
        znesek_piz, znesek_zz, znesek_zap, znesek_starsevsko, znesek_ozp, znesek_do, znesek_akontacija_doh, 
        potni_stroski, malica, st_malic, cena_malice, st_dni_pot, km_enosmerno, cena_km,
        znesek_skupaj, sklic, zapadlost, placan, konto_prispevkov)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (p.zaposleni_id, p.mesec, p.leto, p.vrsta_zaposlitve, p.bruto_placa, p.neto_izplacilo, 
          p.znesek_piz, p.znesek_zz, p.znesek_zap, p.znesek_starsevsko, p.znesek_ozp, p.znesek_do, p.znesek_akontacija_doh, 
          p.potni_stroski, p.malica, p.st_malic, p.cena_malice, p.st_dni_pot, p.km_enosmerno, p.cena_km,
          p.znesek_skupaj, p.sklic, p.zapadlost, 1 if p.placan else 0, p.konto_prispevkov))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.put("/api/place/{id}")
def update_placa(id: int, p: Placa):
    conn = database.get_db()
    c = conn.cursor()
    c.execute("""
        UPDATE place SET zaposleni_id=?, mesec=?, leto=?, vrsta_zaposlitve=?, bruto_placa=?, neto_izplacilo=?, 
        znesek_piz=?, znesek_zz=?, znesek_zap=?, znesek_starsevsko=?, znesek_ozp=?, znesek_do=?, znesek_akontacija_doh=?, 
        potni_stroski=?, malica=?, st_malic=?, cena_malice=?, st_dni_pot=?, km_enosmerno=?, cena_km=?,
        znesek_skupaj=?, sklic=?, zapadlost=?, placan=?, konto_prispevkov=?
        WHERE id=?
    """, (p.zaposleni_id, p.mesec, p.leto, p.vrsta_zaposlitve, p.bruto_placa, p.neto_izplacilo, 
          p.znesek_piz, p.znesek_zz, p.znesek_zap, p.znesek_starsevsko, p.znesek_ozp, p.znesek_do, p.znesek_akontacija_doh, 
          p.potni_stroski, p.malica, p.st_malic, p.cena_malice, p.st_dni_pot, p.km_enosmerno, p.cena_km,
          p.znesek_skupaj, p.sklic, p.zapadlost, 1 if p.placan else 0, p.konto_prispevkov, id))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.delete("/api/place/{id}")
def delete_placa(id: int, force: bool = False):
    conn = database.get_db()
    c = conn.cursor()
    # K2 — ZdavP-2: 5-letna hramba plačilnih listin
    if not force:
        c.execute("SELECT leto, mesec FROM place WHERE id=?", (id,))
        row = c.fetchone()
        if row:
            datum_str = f"{row['leto']}-{['Januar','Februar','Marec','April','Maj','Junij','Julij','Avgust','September','Oktober','November','December'].index(row['mesec'])+1:02d}-01" if row['mesec'] else f"{row['leto']}-01-01"
            h = _preveri_hrambo(datum_str, 'placa')
            if not h['dovoljeno']:
                conn.close()
                return {"status": "warning", "hramba_do": h['hramba_do'],
                        "let": h['let'], "message": h['message']}
    # Obstoječa logika brisanja — nedotaknjena
    c.execute("DELETE FROM place WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.get("/api/place/predlagaj_vrednosti")
def predlagaj_vrednosti(zaposleni_id: int, leto: int, mesec: str):
    # 1. Count working days in the month/year
    month_map = {
        'Januar': 1, 'Februar': 2, 'Marec': 3, 'April': 4, 'Maj': 5, 'Junij': 6,
        'Julij': 7, 'Avgust': 8, 'September': 9, 'Oktober': 10, 'November': 11, 'December': 12
    }
    month = month_map.get(mesec)
    if not month:
        raise HTTPException(status_code=400, detail="Neveljaven mesec.")
    
    import calendar
    from datetime import date
    
    try:
        num_days = calendar.monthrange(leto, month)[1]
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Neveljavno leto ali mesec: {str(e)}")
        
    workdays = 0
    # Fixed Slovenian holidays
    fixed_holidays = [
        (1, 1), (1, 2), # Novo leto
        (2, 8), # Prešernov dan
        (4, 27), # Dan upora proti okupatorju
        (5, 1), (5, 2), # Praznik dela
        (6, 25), # Dan državnosti
        (8, 15), # Marijino vnebovzetje
        (10, 31), # Dan reformacije
        (11, 1), # Dan spomina na mrtve
        (12, 25), # Božič
        (12, 26) # Dan samostojnosti in enotnosti
    ]
    
    # Easter Mondays
    easter_mondays = {
        2024: (4, 1),
        2025: (4, 21),
        2026: (4, 6),
        2027: (3, 29),
        2028: (4, 17),
        2029: (4, 2),
        2030: (4, 22)
    }
    
    easter_mon = easter_mondays.get(leto)
    
    for day in range(1, num_days + 1):
        d = date(leto, month, day)
        if d.weekday() < 5: # Monday to Friday
            is_holiday = (month, day) in fixed_holidays
            if not is_holiday and easter_mon and month == easter_mon[0] and day == easter_mon[1]:
                is_holiday = True
            if not is_holiday:
                workdays += 1
                
    # Proposed lunch allowance: 7.96 EUR per day
    predlagana_malica = round(workdays * 7.96, 2)
    
    # 2. Get proposed travel expenses from potni nalogi
    conn = database.get_db()
    c = conn.cursor()
    c.execute("""
        SELECT SUM(skupni_znesek) as skupaj_pn
        FROM potni_nalogi
        WHERE zaposleni_id = ?
          AND datum_izdaje LIKE ?
    """, (zaposleni_id, f"{leto}-{month:02d}-%"))
    row = c.fetchone()

    # 3. Get employee saved distance
    c.execute("SELECT razdalja_do_podjetja FROM zaposleni WHERE id = ?", (zaposleni_id,))
    z_row = c.fetchone()
    razdalja = z_row['razdalja_do_podjetja'] if z_row else 0.0
    
    conn.close()
    
    potni_stroski = 0.0
    if row and row['skupaj_pn'] is not None:
        potni_stroski = round(row['skupaj_pn'], 2)
        
    return {
        "delovni_dni": workdays,
        "malica": predlagana_malica,
        "potni_stroski": potni_stroski,
        "razdalja": razdalja
    }

@app.post("/api/place/{id}/knjizi")
def api_knjizi_placa(id: int, req: Optional[KnjiziRequest] = None):
    tid = req.temeljnica_id if req else None
    naziv = req.novi_naziv if req else None
    return knjizenje.knjizi_placa(id, tid, naziv)

@app.post("/api/place/{id}/razknjizi")
def api_razknjizi_placa(id: int):
    return knjizenje.razknjizi_placa(id)

# --- OSNOVNA SREDSTVA ---
class OsnovnoSredstvo(BaseModel):
    id: Optional[int] = None
    naziv: str
    aktiven: Optional[bool] = True
    amortizacijska_skupina: Optional[str] = ""
    inventarna_stevilka: str
    datum_nabave: str
    nabavna_vrednost: float
    stopnja_amortizacije: float
    trenutna_vrednost: Optional[float] = 0.0
    tip: Optional[str] = "OS"

@app.get("/api/osnovna_sredstva/next_inv")
def next_inv():
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT inventarna_stevilka FROM osnovna_sredstva ORDER BY id DESC LIMIT 1")
    row = cursor.fetchone()
    conn.close()
    if row and row['inventarna_stevilka']:
        try:
            num = int(row['inventarna_stevilka'])
            return {"stevilka": f"{num+1:03d}"}
        except ValueError:
            pass
    return {"stevilka": "001"}

@app.get("/api/osnovna_sredstva")
def get_osnovna_sredstva():
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM osnovna_sredstva")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

@app.post("/api/osnovna_sredstva")
def create_osnovno_sredstvo(os_obj: OsnovnoSredstvo):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO osnovna_sredstva (naziv, aktiven, amortizacijska_skupina, inventarna_stevilka, datum_nabave, nabavna_vrednost, stopnja_amortizacije, trenutna_vrednost, tip)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (os_obj.naziv, os_obj.aktiven, os_obj.amortizacijska_skupina, os_obj.inventarna_stevilka, os_obj.datum_nabave, os_obj.nabavna_vrednost, os_obj.stopnja_amortizacije, os_obj.trenutna_vrednost, os_obj.tip))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.put("/api/osnovna_sredstva/{id}")
def update_osnovno_sredstvo(id: int, os_obj: OsnovnoSredstvo):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE osnovna_sredstva SET naziv=?, aktiven=?, amortizacijska_skupina=?, inventarna_stevilka=?, datum_nabave=?, nabavna_vrednost=?, stopnja_amortizacije=?, trenutna_vrednost=?, tip=?
        WHERE id = ?
    """, (os_obj.naziv, os_obj.aktiven, os_obj.amortizacijska_skupina, os_obj.inventarna_stevilka, os_obj.datum_nabave, os_obj.nabavna_vrednost, os_obj.stopnja_amortizacije, os_obj.trenutna_vrednost, os_obj.tip, id))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.delete("/api/osnovna_sredstva/{id}")
def delete_osnovno_sredstvo(id: int):
    try:
        conn = database.get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM osnovna_sredstva WHERE id = ?", (id,))
        conn.commit()
        conn.close()
        return {"status": "success"}
    except Exception as e:
        if 'conn' in locals(): conn.close()
        raise HTTPException(status_code=500, detail=str(e))
# --- ZAPOSLENI ---
class Zaposleni(BaseModel):
    id: Optional[int] = None
    ime_priimek: str
    naslov: Optional[str] = None
    davcna_stevilka: Optional[str] = None
    iban: Optional[str] = None
    delovno_mesto: Optional[str] = None
    datum_rojstva: Optional[str] = None
    stevilo_otrok: Optional[int] = 0
    invalid_ali_nega: Optional[bool] = False
    delovna_doba_leta: Optional[int] = 0
    dopust_odmerjen: Optional[int] = 20
    dopust_rocni_popravek: Optional[int] = 0
    posta_kraj: Optional[str] = None
    razdalja_do_podjetja: Optional[float] = 0.0

@app.get("/api/zaposleni")
def get_zaposleni():
    conn = database.get_db()
    c = conn.cursor()
    c.execute("SELECT * FROM zaposleni ORDER BY ime_priimek")
    rows = c.fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.post("/api/zaposleni")
def create_zaposleni(z: Zaposleni):
    conn = database.get_db()
    c = conn.cursor()

    c.execute("""
        INSERT INTO zaposleni (
            ime_priimek, naslov, davcna_stevilka, iban, delovno_mesto, 
            datum_rojstva, stevilo_otrok, invalid_ali_nega, delovna_doba_leta, 
            dopust_odmerjen, dopust_rocni_popravek, posta_kraj, razdalja_do_podjetja
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        z.ime_priimek, z.naslov, z.davcna_stevilka, z.iban, z.delovno_mesto,
        z.datum_rojstva, z.stevilo_otrok, z.invalid_ali_nega, z.delovna_doba_leta,
        z.dopust_odmerjen, z.dopust_rocni_popravek, z.posta_kraj, z.razdalja_do_podjetja
    ))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.put("/api/zaposleni/{id}")
def update_zaposleni(id: int, z: Zaposleni):
    conn = database.get_db()
    c = conn.cursor()

    c.execute("""
        UPDATE zaposleni SET 
            ime_priimek=?, naslov=?, davcna_stevilka=?, iban=?, delovno_mesto=?, 
            datum_rojstva=?, stevilo_otrok=?, invalid_ali_nega=?, delovna_doba_leta=?, 
            dopust_odmerjen=?, dopust_rocni_popravek=?, posta_kraj=?, razdalja_do_podjetja=? 
        WHERE id=?
    """, (
        z.ime_priimek, z.naslov, z.davcna_stevilka, z.iban, z.delovno_mesto,
        z.datum_rojstva, z.stevilo_otrok, z.invalid_ali_nega, z.delovna_doba_leta,
        z.dopust_odmerjen, z.dopust_rocni_popravek, z.posta_kraj, z.razdalja_do_podjetja, id
    ))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.delete("/api/zaposleni/{id}")
def delete_zaposleni(id: int):
    conn = database.get_db()
    c = conn.cursor()
    c.execute("DELETE FROM zaposleni WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return {"status": "success"}

# --- POTNI NALOGI ---
class PotniNalog(BaseModel):
    id: Optional[int] = None
    stevilka_naloga: str
    zaposleni_id: int
    vozilo: Optional[str] = None
    namen: Optional[str] = None
    datum_izdaje: Optional[str] = None
    datum_cas_odhoda: Optional[str] = None
    datum_cas_povratka: Optional[str] = None
    relacija_zacetek: Optional[str] = None
    relacija_cilj: Optional[str] = None
    relacija_konec: Optional[str] = None
    razdalja_km: Optional[float] = 0.0
    znesek_kilometrine: Optional[float] = 0.0
    znesek_dnevnice: Optional[float] = 0.0
    skupni_znesek: Optional[float] = 0.0

@app.get("/api/potni_nalogi")
def get_potni_nalogi():
    conn = database.get_db()
    c = conn.cursor()
    c.execute("""
        SELECT p.*, z.ime_priimek as zaposleni_ime 
        FROM potni_nalogi p 
        LEFT JOIN zaposleni z ON p.zaposleni_id = z.id
        ORDER BY p.id DESC
    """)
    rows = c.fetchall()
    conn.close()
    return [dict(r) for r in rows]

@app.get("/api/potni_nalogi/next_stevilka")
def next_pn_stevilka(leto: str):
    conn = database.get_db()
    c = conn.cursor()
    c.execute("SELECT stevilka_naloga FROM potni_nalogi WHERE stevilka_naloga LIKE ? ORDER BY id DESC LIMIT 1", (f"%{leto}",))
    row = c.fetchone()
    conn.close()
    if row and row['stevilka_naloga']:
        try:
            num = int(row['stevilka_naloga'].split('-')[0])
            return {"stevilka": f"{num+1:03d}-{leto}"}
        except:
            pass
    return {"stevilka": f"001-{leto}"}

@app.post("/api/potni_nalogi")
def create_potni_nalog(p: PotniNalog):
    conn = database.get_db()
    c = conn.cursor()
    c.execute("""
        INSERT INTO potni_nalogi (stevilka_naloga, zaposleni_id, vozilo, namen, datum_izdaje, 
        datum_cas_odhoda, datum_cas_povratka, relacija_zacetek, relacija_cilj, relacija_konec, 
        razdalja_km, znesek_kilometrine, znesek_dnevnice, skupni_znesek)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (p.stevilka_naloga, p.zaposleni_id, p.vozilo, p.namen, p.datum_izdaje, p.datum_cas_odhoda, 
          p.datum_cas_povratka, p.relacija_zacetek, p.relacija_cilj, p.relacija_konec, p.razdalja_km, 
          p.znesek_kilometrine, p.znesek_dnevnice, p.skupni_znesek))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.put("/api/potni_nalogi/{id}")
def update_potni_nalog(id: int, p: PotniNalog):
    conn = database.get_db()
    c = conn.cursor()
    c.execute("""
        UPDATE potni_nalogi SET stevilka_naloga=?, zaposleni_id=?, vozilo=?, namen=?, datum_izdaje=?, 
        datum_cas_odhoda=?, datum_cas_povratka=?, relacija_zacetek=?, relacija_cilj=?, relacija_konec=?, 
        razdalja_km=?, znesek_kilometrine=?, znesek_dnevnice=?, skupni_znesek=?
        WHERE id=?
    """, (p.stevilka_naloga, p.zaposleni_id, p.vozilo, p.namen, p.datum_izdaje, p.datum_cas_odhoda, 
          p.datum_cas_povratka, p.relacija_zacetek, p.relacija_cilj, p.relacija_konec, p.razdalja_km, 
          p.znesek_kilometrine, p.znesek_dnevnice, p.skupni_znesek, id))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.delete("/api/potni_nalogi/{id}")
def delete_potni_nalog(id: int, force: bool = False):
    conn = database.get_db()
    c = conn.cursor()
    # K2 — ZdavP-2: 5-letna hramba potnih nalogov
    if not force:
        c.execute("SELECT datum_izdaje FROM potni_nalogi WHERE id=?", (id,))
        row = c.fetchone()
        if row and row['datum_izdaje']:
            h = _preveri_hrambo(row['datum_izdaje'], 'potni_nalog')
            if not h['dovoljeno']:
                conn.close()
                return {"status": "warning", "hramba_do": h['hramba_do'],
                        "let": h['let'], "message": h['message']}
    # Obstoječa logika brisanja — nedotaknjena
    c.execute("DELETE FROM potni_nalogi WHERE id=?", (id,))
    conn.commit()
    conn.close()
    return {"status": "success"}

@app.post("/api/potni_nalogi/{id}/knjizi")
def api_knjizi_potni_nalog(id: int, req: Optional[KnjiziRequest] = None):
    tid = req.temeljnica_id if req else None
    naziv = req.novi_naziv if req else None
    return knjizenje.knjizi_potni_nalog(id, tid, naziv)

@app.post("/api/potni_nalogi/{id}/razknjizi")
def api_razknjizi_potni_nalog(id: int):
    return knjizenje.razknjizi_potni_nalog(id)

@app.post("/api/amortizacija/{leto}/knjizi")
def api_knjizi_amortizacija(leto: int, req: Optional[KnjiziRequest] = None):
    tid = req.temeljnica_id if req else None
    naziv = req.novi_naziv if req else None
    ids = req.ids if req else None
    return knjizenje.knjizi_amortizacija(leto, tid, naziv, ids)

@app.post("/api/amortizacija/{leto}/razknjizi")
def api_razknjizi_amortizacija(leto: int):
    return knjizenje.razknjizi_amortizacija(leto)

@app.get("/api/vozila")
def get_vozila():
    conn = database.get_db()
    c = conn.cursor()
    c.execute("SELECT DISTINCT vozilo FROM potni_nalogi WHERE vozilo IS NOT NULL AND vozilo != ''")
    rows = c.fetchall()
    conn.close()
    return [r[0] for r in rows]

# --- TARIFE POTANJ (Scraping limitov na 1. v mesecu) ---

@app.get("/api/tarife")
def get_tarife():
    conn = database.get_db()
    c = conn.cursor()
    c.execute("SELECT * FROM tarife_potanj WHERE id = 1")
    row = c.fetchone()
    
    # Preveri, če je danes 1. v mesecu in ali smo ta mesec že preverili
    danes = datetime.now()
    if row and danes.day == 1:
        zadnje = row['zadnje_preverjanje']
        if not zadnje or not zadnje.startswith(danes.strftime("%Y-%m")):
            # Scrapanje - za primer zanesljivosti poskusimo dobiti z urlja, sicer uporabimo statične iz baze
            try:
                # Tu bi šla koda za strganje: requests.get(...)
                pass
                
                # Zapišemo, da smo preverili
                c.execute("UPDATE tarife_potanj SET zadnje_preverjanje=? WHERE id=1", (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),))
                conn.commit()
            except Exception as e:
                print("Napaka pri avtomatskem preverjanju tarif:", e)
                
    # Osvežen row
    c.execute("SELECT * FROM tarife_potanj WHERE id = 1")
    row = c.fetchone()
    conn.close()
    
    if not row:
        return {"kilometrina": 0.43, "dnevnica_polna": 27.81, "dnevnica_polovicna": 13.88, "dnevnica_znizana": 9.69}
    return dict(row)
@app.post("/api/bulk-delete")
async def bulk_delete(request_data: dict):
    module = request_data.get("module")
    ids = request_data.get("ids", [])
    force = request_data.get("force", False)
    if not ids: return {"status": "success", "count": 0}
    
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        if module in ['izdani_racuni', 'prejeti_racuni', 'prejete_ponudbe', 'ponudbe', 'dobropisi', 'prejeti_dobropisi', 'delovni_nalogi']:
            module = 'dokumenti'
        # Faza 2: Za dokumente in izpiske preveri rok hramba pred brisanjem
        #if module == 'dokumenti' and not force:
        #    opozorila = []
        #    for doc_id in ids:
        #        cursor.execute("SELECT datum_izdaje, tip FROM dokumenti WHERE id = ?", (doc_id,))
        #        row = cursor.fetchone()
        #        if row:
        #            h = _preveri_hrambo(row['datum_izdaje'] or '', row['tip'] or '')
        #            if not h['dovoljeno']:
        #                opozorila.append({'id': doc_id, 'hramba_do': h['hramba_do'], 'message': h['message']})
        #    if opozorila:
        #        conn.close()
        #        return {"status": "warning", "opozorila": opozorila,
        #                "message": f"{len(opozorila)} listin ima še aktivni rok hramba. Pošljite force=true za prisilno brisanje."}
        if module == 'partnerji':
            for id in ids:
                cursor.execute("SELECT COUNT(*) as cnt FROM dokumenti WHERE partner_id = ?", (id,))
                if cursor.fetchone()['cnt'] > 0:
                    raise HTTPException(status_code=400, detail=f"Partnerja {id} ni mogoče brisati, ker ima vezane dokumente.")
            cursor.execute(f"DELETE FROM partnerji WHERE id IN ({','.join(['?']*len(ids))})", ids)
        elif module == 'dokumenti':
            cursor.execute(f"DELETE FROM dokumenti_postavke WHERE dokument_id IN ({','.join(['?']*len(ids))})", ids)
            cursor.execute(f"DELETE FROM dokumenti WHERE id IN ({','.join(['?']*len(ids))})", ids)
        elif module == 'izpiski':
            cursor.execute(f"DELETE FROM izpiski_postavke WHERE izpisek_id IN ({','.join(['?']*len(ids))})", ids)
            cursor.execute(f"DELETE FROM izpiski_glava WHERE id IN ({','.join(['?']*len(ids))})", ids)
        elif module == 'zaposleni':
            cursor.execute(f"DELETE FROM zaposleni WHERE id IN ({','.join(['?']*len(ids))})", ids)
        elif module == 'potni_nalogi':
            cursor.execute(f"DELETE FROM potni_nalogi WHERE id IN ({','.join(['?']*len(ids))})", ids)
        elif module == 'osnovna_sredstva':
            cursor.execute(f"DELETE FROM osnovna_sredstva WHERE id IN ({','.join(['?']*len(ids))})", ids)
        elif module == 'place':
            cursor.execute(f"DELETE FROM place WHERE id IN ({','.join(['?']*len(ids))})", ids)
        elif module == 'konti':
            cursor.execute(f"DELETE FROM kontni_nacrt WHERE id IN ({','.join(['?']*len(ids))})", ids)
            
        conn.commit()
    except Exception as e:
        conn.rollback()
        if isinstance(e, HTTPException): raise e
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()
    return {"status": "success", "count": len(ids)}

# ==============================================================================
# FAZA 3.2 — Posodobitev trenutna_vrednost po obračunu amortizacije (SRS 3.18)
# ==============================================================================
@app.post("/api/amortizacija/{leto}/posodobi_vrednosti")
def posodobi_vrednosti_os(leto: int):
    """Posodobi trenutna_vrednost vseh OS glede na knjiženo amortizacijo (konto 050)."""
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, nabavna_vrednost FROM osnovna_sredstva WHERE aktiven = 1")
        sredstva = cursor.fetchall()
        for s in sredstva:
            cursor.execute("""
                SELECT COALESCE(SUM(znesek_v_dobro), 0) as akumulirana
                FROM temeljnice_postavke
                WHERE konto = '050' AND dokument_id = ? AND dokument_tip = 'amortizacija'
            """, (s['id'],))
            akumulirana = cursor.fetchone()['akumulirana'] or 0.0
            preostala = max(0.0, (s['nabavna_vrednost'] or 0.0) - akumulirana)
            cursor.execute("UPDATE osnovna_sredstva SET trenutna_vrednost = ? WHERE id = ?",
                           (round(preostala, 2), s['id']))
        conn.commit()
        return {"status": "success", "posodobljeno": len(sredstva)}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


# ==============================================================================
# FAZA 4 — DDV-O poročilo (ZDDV-1, čl. 88)
# ==============================================================================
@app.get("/api/reports/ddv_o")
def get_ddv_o(leto: int, mesec: Optional[int] = None, cetrtletje: Optional[int] = None):
    """
    DDV-O poročilo: vstopni in izstopni DDV po stopnjah za izbrano obdobje.
    Parametri: leto (obvezno), mesec (1-12) ali cetrtletje (1-4), ali samo leto (celo leto).
    """
    import calendar
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        # Določitev datumskega razpona
        if mesec and 1 <= mesec <= 12:
            _, zadnji_dan = calendar.monthrange(leto, mesec)
            dat_od = f"{leto}-{mesec:02d}-01"
            dat_do = f"{leto}-{mesec:02d}-{zadnji_dan:02d}"
            opis_obdobja = f"{mesec:02d}/{leto}"
        elif cetrtletje and 1 <= cetrtletje <= 4:
            mesec_od = (cetrtletje - 1) * 3 + 1
            mesec_do = cetrtletje * 3
            _, zadnji_dan = calendar.monthrange(leto, mesec_do)
            dat_od = f"{leto}-{mesec_od:02d}-01"
            dat_do = f"{leto}-{mesec_do:02d}-{zadnji_dan:02d}"
            opis_obdobja = f"Q{cetrtletje}/{leto}"
        else:
            dat_od = f"{leto}-01-01"
            dat_do = f"{leto}-12-31"
            opis_obdobja = str(leto)

        def ddv_po_stopnjah(tipi_dokumentov):
            """Sešteje neto osnovo in DDV po stopnjah za podane tipe dokumentov."""
            placeholders = ','.join(['?'] * len(tipi_dokumentov))
            cursor.execute(f"""
                SELECT dp.stopnja_ddv,
                       ROUND(SUM(dp.kolicina * dp.cena_enote * (1 - dp.popust/100.0)), 2) as osnova,
                       ROUND(SUM(dp.kolicina * dp.cena_enote * (1 - dp.popust/100.0) * dp.stopnja_ddv / 100.0), 2) as ddv
                FROM dokumenti_postavke dp
                JOIN dokumenti d ON dp.dokument_id = d.id
                WHERE d.tip IN ({placeholders})
                  AND d.datum_izdaje BETWEEN ? AND ?
                GROUP BY dp.stopnja_ddv
                ORDER BY dp.stopnja_ddv DESC
            """, (*tipi_dokumentov, dat_od, dat_do))
            return [dict(r) for r in cursor.fetchall()]

        # Izstopni DDV: izdani računi + dobropisi (dobropisi zmanjšajo izstopni DDV)
        izstopni_racuni = ddv_po_stopnjah(['izdani_racuni'])
        izstopni_dobropisi = ddv_po_stopnjah(['dobropisi'])

        # Združimo in odštejemo dobropise
        izstopni_map = {}
        for r in izstopni_racuni:
            izstopni_map[r['stopnja_ddv']] = {'stopnja_ddv': r['stopnja_ddv'],
                                               'osnova': r['osnova'], 'ddv': r['ddv']}
        for r in izstopni_dobropisi:
            s = r['stopnja_ddv']
            if s in izstopni_map:
                izstopni_map[s]['osnova'] = round(izstopni_map[s]['osnova'] - r['osnova'], 2)
                izstopni_map[s]['ddv'] = round(izstopni_map[s]['ddv'] - r['ddv'], 2)
            else:
                izstopni_map[s] = {'stopnja_ddv': s, 'osnova': -r['osnova'], 'ddv': -r['ddv']}

        # K3 — ZDDV-1, čl. 76a: Samoobdavčitev — izstopni del (obveznost DDV)
        cursor.execute("""
            SELECT stopnja_ddv_samo as stopnja_ddv,
                   ROUND(SUM(znesek_brez_ddv), 2) as osnova,
                   ROUND(SUM(znesek_brez_ddv * stopnja_ddv_samo / 100.0), 2) as ddv
            FROM dokumenti
            WHERE tip = 'prejeti_racuni' AND samoobdavcitev = 1
              AND datum_izdaje BETWEEN ? AND ?
            GROUP BY stopnja_ddv_samo
        """, (dat_od, dat_do))
        for r in cursor.fetchall():
            s = float(r['stopnja_ddv'] or 22)
            entry = izstopni_map.get(s, {'stopnja_ddv': s, 'osnova': 0.0, 'ddv': 0.0})
            entry['osnova'] = round(entry['osnova'] + (r['osnova'] or 0), 2)
            entry['ddv'] = round(entry['ddv'] + (r['ddv'] or 0), 2)
            entry['samoobdavcitev_ddv'] = round((entry.get('samoobdavcitev_ddv') or 0) + (r['ddv'] or 0), 2)
            izstopni_map[s] = entry
        izstopni = sorted(izstopni_map.values(), key=lambda x: -x['stopnja_ddv'])

        # Vstopni DDV: prejeti računi − prejeti dobropisi
        vstopni_racuni = ddv_po_stopnjah(['prejeti_racuni'])
        vstopni_dobropisi = ddv_po_stopnjah(['prejeti_dobropisi'])
        vstopni_map = {}
        for r in vstopni_racuni:
            vstopni_map[r['stopnja_ddv']] = {'stopnja_ddv': r['stopnja_ddv'],
                                              'osnova': r['osnova'], 'ddv': r['ddv']}
        for r in vstopni_dobropisi:
            s = r['stopnja_ddv']
            if s in vstopni_map:
                vstopni_map[s]['osnova'] = round(vstopni_map[s]['osnova'] - r['osnova'], 2)
                vstopni_map[s]['ddv'] = round(vstopni_map[s]['ddv'] - r['ddv'], 2)
            else:
                vstopni_map[s] = {'stopnja_ddv': s, 'osnova': -r['osnova'], 'ddv': -r['ddv']}

        # K3 — ZDDV-1, čl. 76a: Samoobdavčitev — vstopni del (odbitek DDV)
        cursor.execute("""
            SELECT stopnja_ddv_samo as stopnja_ddv,
                   ROUND(SUM(znesek_brez_ddv), 2) as osnova,
                   ROUND(SUM(znesek_brez_ddv * stopnja_ddv_samo / 100.0), 2) as ddv
            FROM dokumenti
            WHERE tip = 'prejeti_racuni' AND samoobdavcitev = 1
              AND datum_izdaje BETWEEN ? AND ?
            GROUP BY stopnja_ddv_samo
        """, (dat_od, dat_do))
        for r in cursor.fetchall():
            s = float(r['stopnja_ddv'] or 22)
            entry = vstopni_map.get(s, {'stopnja_ddv': s, 'osnova': 0.0, 'ddv': 0.0})
            entry['osnova'] = round(entry['osnova'] + (r['osnova'] or 0), 2)
            entry['ddv'] = round(entry['ddv'] + (r['ddv'] or 0), 2)
            entry['samoobdavcitev_ddv'] = round((entry.get('samoobdavcitev_ddv') or 0) + (r['ddv'] or 0), 2)
            vstopni_map[s] = entry
        vstopni = sorted(vstopni_map.values(), key=lambda x: -x['stopnja_ddv'])

        izstopni_ddv_skupaj = round(sum(r['ddv'] for r in izstopni), 2)
        vstopni_ddv_skupaj = round(sum(r['ddv'] for r in vstopni), 2)
        razlika = round(izstopni_ddv_skupaj - vstopni_ddv_skupaj, 2)

        return {
            "obdobje": {"od": dat_od, "do": dat_do, "opis": opis_obdobja},
            "izstopni": izstopni,
            "vstopni": vstopni,
            "izstopni_osnova_skupaj": round(sum(r['osnova'] for r in izstopni), 2),
            "izstopni_ddv_skupaj": izstopni_ddv_skupaj,
            "vstopni_osnova_skupaj": round(sum(r['osnova'] for r in vstopni), 2),
            "vstopni_ddv_skupaj": vstopni_ddv_skupaj,
            "razlika_ddv": razlika,
            "tip_razlike": "obveznost" if razlika > 0 else ("presežek" if razlika < 0 else "izenačeno")
        }
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/api/reports/ddv_o/export")
def export_ddv_o(leto: int, mesec: Optional[int] = None, cetrtletje: Optional[int] = None):
    """Izvozi DDV-O poročilo v PDF (ZDDV-1, čl. 88)."""
    from fpdf import FPDF
    # Pridobi podatke iz obstoječega endpointa
    data = get_ddv_o(leto=leto, mesec=mesec, cetrtletje=cetrtletje)
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT naziv, davcna_stevilka FROM nastavitve WHERE id = 1")
    company = cursor.fetchone()
    conn.close()

    pdf = FPDF()
    pdf.add_font('DejaVu', '', 'DejaVuSans.ttf')
    pdf.add_font('DejaVu', 'B', 'DejaVuSans-Bold.ttf')
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # Glava
    pdf.set_font('DejaVu', 'B', 14)
    pdf.cell(0, 10, f"DDV-O POROČILO — {data['obdobje']['opis']}", ln=1, align='C')
    pdf.set_font('DejaVu', '', 9)
    if company:
        pdf.cell(0, 5, f"{company['naziv']}  |  ID za DDV: SI{re.sub(r'[^0-9]', '', company['davcna_stevilka'] or '')}", ln=1, align='C')
    pdf.ln(5)

    def tabela_ddv(naslov, vrstice, fill_r, fill_g, fill_b):
        pdf.set_font('DejaVu', 'B', 10)
        pdf.set_fill_color(fill_r, fill_g, fill_b)
        pdf.cell(0, 8, naslov, ln=1, fill=True)
        pdf.set_font('DejaVu', 'B', 9)
        pdf.cell(60, 7, 'DDV stopnja', 1, 0, 'C', True)
        pdf.cell(60, 7, 'Osnova (€)', 1, 0, 'R', True)
        pdf.cell(60, 7, 'DDV (€)', 1, 1, 'R', True)
        pdf.set_font('DejaVu', '', 9)
        for r in vrstice:
            stopnja = r['stopnja_ddv']
            label = f"{stopnja:.4g}%" if stopnja > 0 else "0% (oproščeno)"
            pdf.cell(60, 6, label, 1, 0, 'C')
            pdf.cell(60, 6, format_money(r['osnova']), 1, 0, 'R')
            pdf.cell(60, 6, format_money(r['ddv']), 1, 1, 'R')
        pdf.set_font('DejaVu', 'B', 9)
        pdf.cell(60, 6, 'SKUPAJ', 1, 0, 'C', True)
        pdf.cell(60, 6, format_money(sum(r['osnova'] for r in vrstice)), 1, 0, 'R', True)
        pdf.cell(60, 6, format_money(sum(r['ddv'] for r in vrstice)), 1, 1, 'R', True)
        pdf.ln(4)

    tabela_ddv("IZSTOPNI DDV (izdani računi)", data['izstopni'], 220, 235, 255)
    tabela_ddv("VSTOPNI DDV (prejeti računi)", data['vstopni'], 220, 255, 220)

    # Razlika
    pdf.set_font('DejaVu', 'B', 11)
    razlika = data['razlika_ddv']
    tip = data['tip_razlike'].upper()
    pdf.set_fill_color(255, 240, 200)
    pdf.cell(0, 9, f"RAZLIKA DDV ({tip}): {format_money(abs(razlika))}", ln=1, fill=True, align='R')

    pdf_bytes = pdf.output()
    fn = f"DDV-O_{data['obdobje']['opis'].replace('/', '-')}.pdf"
    return Response(content=bytes(pdf_bytes), media_type="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename={fn}"})


# ==============================================================================
# FAZA 5 — Plačilna lista za tisk (ZDR-1, SRS 29)
# ==============================================================================
@app.get("/api/place/{id}/pdf")
def get_placa_pdf(id: int):
    """Generira PDF plačilno listo (obračunski list) za zaposlenega ali s.p. (ZDR-1, čl. 134)."""
    from fpdf import FPDF
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT p.*, z.ime_priimek, z.iban as zaposleni_iban, z.naslov as zaposleni_naslov,
                   z.davcna_stevilka as zaposleni_davcna
            FROM place p
            LEFT JOIN zaposleni z ON p.zaposleni_id = z.id
            WHERE p.id = ?
        """, (id,))
        p = cursor.fetchone()
        if not p:
            raise HTTPException(status_code=404, detail="Obračun plače ne obstaja.")
        cursor.execute("SELECT * FROM nastavitve WHERE id = 1")
        company = cursor.fetchone()
    finally:
        conn.close()

    pdf = FPDF()
    pdf.add_font('DejaVu', '', 'DejaVuSans.ttf')
    pdf.add_font('DejaVu', 'B', 'DejaVuSans-Bold.ttf')
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # Glava
    pdf.set_font('DejaVu', 'B', 13)
    pdf.set_text_color(25, 42, 86)
    vrsta_doc = "OBRAČUN PRISPEVKOV" if p['vrsta_zaposlitve'] in ['sp_100', 'sp_50'] else "PLAČILNA LISTA"
    pdf.cell(0, 9, f"{vrsta_doc} — {p['mesec']} {p['leto']}", ln=1)
    pdf.set_text_color(0, 0, 0)
    pdf.set_draw_color(25, 42, 86)
    pdf.set_line_width(0.4)
    pdf.line(10, pdf.get_y(), 200, pdf.get_y())
    pdf.ln(3)

    # Podjetje in zaposleni
    pdf.set_font('DejaVu', '', 9)
    if company:
        pdf.cell(95, 5, f"Delodajalec: {company['naziv']}", ln=0)
    pdf.cell(95, 5, f"Delavec / Zavezanec: {p['ime_priimek'] or ''}", ln=1)
    if company:
        pdf.cell(95, 5, f"ID za DDV: {company.get('davcna_stevilka', '')}", ln=0)
    if p['zaposleni_davcna']:
        pdf.cell(95, 5, f"Davčna št.: {p['zaposleni_davcna']}", ln=1)
    else:
        pdf.ln(5)
    pdf.ln(4)

    # Tabela obračuna
    def vrstica(opis, znesek, bold=False, sign=''):
        pdf.set_font('DejaVu', 'B' if bold else '', 9)
        pdf.cell(130, 6, opis, border='B', ln=0)
        z_str = format_money(abs(znesek)) if znesek else "0,00 €"
        pdf.cell(60, 6, f"{sign}{z_str}", border='B', ln=1, align='R')

    pdf.set_fill_color(230, 230, 230)
    pdf.set_font('DejaVu', 'B', 9)
    pdf.cell(130, 7, 'Postavka', 1, 0, 'L', True)
    pdf.cell(60, 7, 'Znesek', 1, 1, 'R', True)

    if p['vrsta_zaposlitve'] in ['sp_100', 'sp_50']:
        # S.P. format
        vrstica("Osnova za prispevke (bruto)", p['bruto_placa'], bold=True)
        vrstica("  − Pokojninsko in invalidsko zavarovanje (PIZ)", p['znesek_piz'], sign='−')
        vrstica("  − Zdravstveno zavarovanje (ZZ)", p['znesek_zz'], sign='−')
        vrstica("  − Zavarovanje za primer brezposelnosti", p['znesek_zap'], sign='−')
        vrstica("  − Starševsko varstvo", p['znesek_starsevsko'], sign='−')
        vrstica("  − Obvezno zdravstveno zavarovanje (OZP)", p['znesek_ozp'], sign='−')
        vrstica("  − Dolgotrajna oskrba (DO)", p['znesek_do'] or 0, sign='−')
        pdf.set_font('DejaVu', 'B', 9)
        skupaj_prisp = ((p['znesek_piz'] or 0) + (p['znesek_zz'] or 0) + (p['znesek_zap'] or 0) +
                        (p['znesek_starsevsko'] or 0) + (p['znesek_ozp'] or 0) + (p['znesek_do'] or 0))
        vrstica("SKUPAJ PRISPEVKI S.P.", skupaj_prisp, bold=True)
        if p['potni_stroski']:
            vrstica("  + Povračilo prevoza na delo", p['potni_stroski'], sign='+')
        if p['malica']:
            vrstica("  + Povračilo prehrane med delom", p['malica'], sign='+')
        pdf.ln(2)
        pdf.set_font('DejaVu', 'B', 11)
        pdf.set_fill_color(200, 220, 255)
        pdf.cell(130, 8, "SKUPAJ ZA PLAČILO:", 'T', 0, 'L', True)
        pdf.cell(60, 8, format_money(p['znesek_skupaj'] or skupaj_prisp), 'T', 1, 'R', True)
    else:
        # Zaposleni format
        vrstica("BRUTO PLAČA", p['bruto_placa'], bold=True)
        vrstica("  − Prispevek PIZ delojemalec (15,5%)", p['znesek_piz'], sign='−')
        vrstica("  − Prispevek ZZ delojemalec (6,36%)", p['znesek_zz'], sign='−')
        vrstica("  − Prispevek za brezposelnost (0,14%)", p['znesek_zap'], sign='−')
        vrstica("  − Starševsko varstvo (0,10%)", p['znesek_starsevsko'], sign='−')
        vrstica("  − OZP (0,53%)", p['znesek_ozp'], sign='−')
        osnova_doh = (p['bruto_placa'] or 0) - ((p['znesek_piz'] or 0) + (p['znesek_zz'] or 0) +
                     (p['znesek_zap'] or 0) + (p['znesek_starsevsko'] or 0) + (p['znesek_ozp'] or 0))
        vrstica("= OSNOVA ZA DOHODNINO", osnova_doh, bold=True)
        vrstica("  − Akontacija dohodnine", p['znesek_akontacija_doh'] or 0, sign='−')
        vrstica("= NETO PLAČA", p['neto_izplacilo'], bold=True)
        if p['potni_stroski']:
            vrstica("  + Povračilo prevoza", p['potni_stroski'], sign='+')
        if p['malica']:
            vrstica("  + Povračilo prehrane", p['malica'], sign='+')
        pdf.ln(2)
        pdf.set_font('DejaVu', 'B', 11)
        pdf.set_fill_color(200, 220, 255)
        pdf.cell(130, 8, "SKUPAJ ZA IZPLAČILO:", 'T', 0, 'L', True)
        pdf.cell(60, 8, format_money(p['znesek_skupaj'] or 0), 'T', 1, 'R', True)

    # Plačilni podatki
    pdf.ln(5)
    pdf.set_font('DejaVu', '', 8)
    pdf.set_text_color(80, 80, 80)
    if p['zaposleni_iban']:
        pdf.cell(0, 4, f"IBAN za izplačilo: {p['zaposleni_iban']}", ln=1)
    if p['sklic']:
        pdf.cell(0, 4, f"Sklic: {p['sklic']}", ln=1)
    if p['zapadlost']:
        pdf.cell(0, 4, f"Rok izplačila: {p['zapadlost']}", ln=1)
    pdf.set_text_color(0, 0, 0)

    pdf_bytes = pdf.output()
    fn = f"placilna_lista_{p['mesec']}_{p['leto']}_{(p['ime_priimek'] or 'sp').replace(' ', '_')}.pdf"
    return Response(content=bytes(pdf_bytes), media_type="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename={fn}"})


# ==============================================================================
# FAZA 6 — UJP preverjanje partnerja
# ==============================================================================
@app.get("/api/partnerji/{id}/ujp_check")
def ujp_check_partner(id: int):
    """
    Preveri ali je partner vpisan v UJP B2B register (javna baza).
    Rezultat shrani v partnerji.ujp_subjekt za kasnejšo uporabo.
    """
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT naziv, davcna_stevilka, ujp_subjekt, ujp_zadnji_check FROM partnerji WHERE id = ?", (id,))
        partner = cursor.fetchone()
        if not partner:
            raise HTTPException(status_code=404, detail="Partner ne obstaja.")

        davcna = re.sub(r'[^0-9]', '', partner['davcna_stevilka'] or '')
        ujp_subjekt = False
        opomba = ""

        try:
            # UJP javni iskalnik — poskusimo z GET zahtevo
            url = f"https://www.ujp.gov.si/subjekti/?davcna={davcna}"
            resp = requests.get(url, timeout=5)
            # Hevristično: če stran vsebuje davčno številko v tabeli rezultatov, je subjekt registriran
            if davcna and davcna in resp.text and 'e-Račun' in resp.text:
                ujp_subjekt = True
                opomba = "Partner je najden v UJP registru subjektov."
            else:
                ujp_subjekt = False
                opomba = "Partner ni najden v UJP registru (ali ni dostopa do interneta)."
        except Exception as e:
            opomba = f"Preverjanje ni uspelo: {str(e)[:100]}"

        from datetime import date
        cursor.execute(
            "UPDATE partnerji SET ujp_subjekt = ?, ujp_zadnji_check = ? WHERE id = ?",
            (1 if ujp_subjekt else 0, date.today().isoformat(), id)
        )
        conn.commit()
        return {
            "partner_id": id,
            "naziv": partner['naziv'],
            "davcna_stevilka": partner['davcna_stevilka'],
            "ujp_subjekt": ujp_subjekt,
            "ujp_zadnji_check": date.today().isoformat(),
            "opomba": opomba
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


# ==============================================================================
# FAZA 7 — Enostavno knjigovodstvo: poslovne knjige (SRS 30)
# ==============================================================================
@app.get("/api/reports/kpo")
def get_kpo(leto: int, format: str = "json"):
    """
    Knjiga prihodkov in odhodkov (KPO) za enostavno knjigovodstvo (SRS 30).
    Evidentira plačane prihodke in plačane odhodke po datumu plačila.
    format: 'json', 'pdf', ali 'csv'
    """
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        # Prihodki = plačani izdani računi, po datumu plačila
        cursor.execute("""
            SELECT d.datum_placila as datum, d.stevilka, p.naziv as partner,
                   'Prihodek' as vrsta, d.znesek_skupaj as prihodek, 0.0 as odhodek,
                   d.znesek_ddv, d.znesek_brez_ddv
            FROM dokumenti d
            LEFT JOIN partnerji p ON d.partner_id = p.id
            WHERE d.tip = 'izdani_racuni'
              AND d.status = 'plačano'
              AND strftime('%Y', COALESCE(d.datum_placila, d.datum_izdaje)) = ?
            ORDER BY d.datum_placila ASC, d.id ASC
        """, (str(leto),))
        prihodki = [dict(r) for r in cursor.fetchall()]

        # Odhodki = plačani prejeti računi, po datumu plačila
        cursor.execute("""
            SELECT d.datum_placila as datum, d.stevilka, p.naziv as partner,
                   'Odhodek' as vrsta, 0.0 as prihodek, d.znesek_skupaj as odhodek,
                   d.znesek_ddv, d.znesek_brez_ddv
            FROM dokumenti d
            LEFT JOIN partnerji p ON d.partner_id = p.id
            WHERE d.tip = 'prejeti_racuni'
              AND d.status = 'plačano'
              AND strftime('%Y', COALESCE(d.datum_placila, d.datum_izdaje)) = ?
            ORDER BY d.datum_placila ASC, d.id ASC
        """, (str(leto),))
        odhodki = [dict(r) for r in cursor.fetchall()]

        vse = sorted(prihodki + odhodki, key=lambda x: (x['datum'] or ''))
        skupaj_prihodki = sum(r['prihodek'] for r in prihodki)
        skupaj_odhodki = sum(r['odhodek'] for r in odhodki)

        if format == 'csv':
            import io as _io
            import csv as _csv
            output = _io.StringIO()
            writer = _csv.writer(output, delimiter=';')
            writer.writerow(['Datum', 'Številka', 'Partner', 'Vrsta', 'Prihodek (€)', 'Odhodek (€)'])
            for r in vse:
                writer.writerow([r['datum'], r['stevilka'], r['partner'], r['vrsta'],
                                  f"{r['prihodek']:.2f}", f"{r['odhodek']:.2f}"])
            writer.writerow(['', '', '', 'SKUPAJ', f"{skupaj_prihodki:.2f}", f"{skupaj_odhodki:.2f}"])
            return Response(content=output.getvalue().encode('utf-8-sig'),
                            media_type="text/csv",
                            headers={"Content-Disposition": f"attachment; filename=KPO_{leto}.csv"})

        if format == 'pdf':
            from fpdf import FPDF
            cursor.execute("SELECT naziv FROM nastavitve WHERE id = 1")
            company = cursor.fetchone()
            pdf = FPDF()
            pdf.add_font('DejaVu', '', 'DejaVuSans.ttf')
            pdf.add_font('DejaVu', 'B', 'DejaVuSans-Bold.ttf')
            pdf.set_auto_page_break(auto=True, margin=15)
            pdf.add_page(orientation='L')
            pdf.set_font('DejaVu', 'B', 12)
            pdf.cell(0, 9, f"KNJIGA PRIHODKOV IN ODHODKOV — {leto}", ln=1, align='C')
            if company:
                pdf.set_font('DejaVu', '', 9)
                pdf.cell(0, 5, company['naziv'], ln=1, align='C')
            pdf.ln(3)
            pdf.set_fill_color(230, 230, 230)
            pdf.set_font('DejaVu', 'B', 8)
            pdf.cell(25, 7, 'Datum', 1, 0, 'C', True)
            pdf.cell(30, 7, 'Številka', 1, 0, 'C', True)
            pdf.cell(80, 7, 'Partner', 1, 0, 'L', True)
            pdf.cell(25, 7, 'Vrsta', 1, 0, 'C', True)
            pdf.cell(40, 7, 'Prihodek (€)', 1, 0, 'R', True)
            pdf.cell(40, 7, 'Odhodek (€)', 1, 1, 'R', True)
            pdf.set_font('DejaVu', '', 8)
            for r in vse:
                pdf.cell(25, 6, str(r['datum'] or ''), 1, 0, 'C')
                pdf.cell(30, 6, str(r['stevilka'] or ''), 1, 0, 'C')
                pdf.cell(80, 6, str(r['partner'] or '')[:45], 1, 0, 'L')
                pdf.cell(25, 6, r['vrsta'], 1, 0, 'C')
                pdf.cell(40, 6, f"{r['prihodek']:.2f}" if r['prihodek'] else '', 1, 0, 'R')
                pdf.cell(40, 6, f"{r['odhodek']:.2f}" if r['odhodek'] else '', 1, 1, 'R')
            pdf.set_font('DejaVu', 'B', 8)
            pdf.set_fill_color(200, 220, 255)
            pdf.cell(160, 7, 'SKUPAJ', 1, 0, 'R', True)
            pdf.cell(40, 7, f"{skupaj_prihodki:.2f}", 1, 0, 'R', True)
            pdf.cell(40, 7, f"{skupaj_odhodki:.2f}", 1, 1, 'R', True)
            pdf_bytes = pdf.output()
            return Response(content=bytes(pdf_bytes), media_type="application/pdf",
                            headers={"Content-Disposition": f"attachment; filename=KPO_{leto}.pdf"})

        return {
            "leto": leto,
            "vnosi": vse,
            "skupaj_prihodki": round(skupaj_prihodki, 2),
            "skupaj_odhodki": round(skupaj_odhodki, 2),
            "poslovni_izid": round(skupaj_prihodki - skupaj_odhodki, 2)
        }
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/api/reports/knjiga_terjatev")
def get_knjiga_terjatev(leto: int):
    """Knjiga terjatev do kupcev za enostavno knjigovodstvo (SRS 30)."""
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT d.id, d.stevilka, d.datum_izdaje, d.datum_zapadlosti, d.datum_placila,
                   d.znesek_skupaj, d.status,
                   p.naziv as partner,
                   COALESCE(
                       (SELECT SUM(znesek) FROM placila_povezave WHERE dokument_id = d.id), 0
                   ) as placano_znesek
            FROM dokumenti d
            LEFT JOIN partnerji p ON d.partner_id = p.id
            WHERE d.tip = 'izdani_racuni'
              AND strftime('%Y', d.datum_izdaje) = ?
            ORDER BY d.datum_izdaje ASC
        """, (str(leto),))
        rows = [dict(r) for r in cursor.fetchall()]
        for r in rows:
            r['odprto'] = round(r['znesek_skupaj'] - (r['placano_znesek'] or 0), 2)
        return {
            "leto": leto,
            "terjatve": rows,
            "skupaj_znesek": round(sum(r['znesek_skupaj'] for r in rows), 2),
            "skupaj_odprto": round(sum(r['odprto'] for r in rows), 2),
            "skupaj_placano": round(sum(r['placano_znesek'] or 0 for r in rows), 2)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/api/reports/knjiga_obveznosti")
def get_knjiga_obveznosti(leto: int):
    """Knjiga obveznosti do dobaviteljev za enostavno knjigovodstvo (SRS 30)."""
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT d.id, d.stevilka, d.interna_stevilka, d.datum_izdaje, d.datum_zapadlosti, d.datum_placila,
                   d.znesek_skupaj, d.status,
                   p.naziv as partner,
                   COALESCE(
                       (SELECT SUM(znesek) FROM placila_povezave WHERE dokument_id = d.id), 0
                   ) as placano_znesek
            FROM dokumenti d
            LEFT JOIN partnerji p ON d.partner_id = p.id
            WHERE d.tip = 'prejeti_racuni'
              AND strftime('%Y', d.datum_izdaje) = ?
            ORDER BY d.datum_izdaje ASC
        """, (str(leto),))
        rows = [dict(r) for r in cursor.fetchall()]
        for r in rows:
            r['odprto'] = round(r['znesek_skupaj'] - (r['placano_znesek'] or 0), 2)
        return {
            "leto": leto,
            "obveznosti": rows,
            "skupaj_znesek": round(sum(r['znesek_skupaj'] for r in rows), 2),
            "skupaj_odprto": round(sum(r['odprto'] for r in rows), 2),
            "skupaj_placano": round(sum(r['placano_znesek'] or 0 for r in rows), 2)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/api/reports/register_os")
def get_register_os(leto: int, format: str = "json"):
    """Register opredmetenih osnovnih sredstev (SRS 30) s stanjem amortizacije za izbrano leto."""
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM osnovna_sredstva ORDER BY inventarna_stevilka ASC")
        sredstva = cursor.fetchall()
        rezultati = []
        for s in sredstva:
            nabavna = s['nabavna_vrednost'] or 0.0
            stopnja = s['stopnja_amortizacije'] or 0.0
            # Akumulirana amortizacija do konca izbranega leta
            cursor.execute("""
                SELECT COALESCE(SUM(p.znesek_v_dobro), 0) as akumulirana
                FROM temeljnice_postavke p
                JOIN temeljnice t ON p.temeljnica_id = t.id
                WHERE p.konto = '050' AND p.dokument_id = ? AND p.dokument_tip = 'amortizacija'
                  AND t.poslovno_leto <= ?
            """, (s['id'], leto))
            akumulirana = cursor.fetchone()['akumulirana'] or 0.0
            # Amortizacija samo za izbrano leto
            cursor.execute("""
                SELECT COALESCE(SUM(p.znesek_v_dobro), 0) as am_leto
                FROM temeljnice_postavke p
                JOIN temeljnice t ON p.temeljnica_id = t.id
                WHERE p.konto = '050' AND p.dokument_id = ? AND p.dokument_tip = 'amortizacija'
                  AND t.poslovno_leto = ?
            """, (s['id'], leto))
            am_leto = cursor.fetchone()['am_leto'] or 0.0
            preostala = max(0.0, nabavna - akumulirana)
            rezultati.append({
                "id": s['id'],
                "inventarna_stevilka": s['inventarna_stevilka'],
                "naziv": s['naziv'],
                "tip": s['tip'],
                "datum_nabave": s['datum_nabave'],
                "nabavna_vrednost": round(nabavna, 2),
                "stopnja_amortizacije": stopnja,
                "amortizacija_leto": round(am_leto, 2),
                "akumulirana_amortizacija": round(akumulirana, 2),
                "sedanja_vrednost": round(preostala, 2),
                "aktiven": bool(s['aktiven'])
            })

        if format == 'pdf':
            from fpdf import FPDF
            cursor.execute("SELECT naziv FROM nastavitve WHERE id = 1")
            company = cursor.fetchone()
            pdf = FPDF()
            pdf.add_font('DejaVu', '', 'DejaVuSans.ttf')
            pdf.add_font('DejaVu', 'B', 'DejaVuSans-Bold.ttf')
            pdf.set_auto_page_break(auto=True, margin=15)
            pdf.add_page(orientation='L')
            pdf.set_font('DejaVu', 'B', 11)
            pdf.cell(0, 9, f"REGISTER OSNOVNIH SREDSTEV — stanje {leto}", ln=1, align='C')
            if company:
                pdf.set_font('DejaVu', '', 9)
                pdf.cell(0, 5, company['naziv'], ln=1, align='C')
            pdf.ln(3)
            pdf.set_fill_color(230, 230, 230)
            pdf.set_font('DejaVu', 'B', 7)
            for h, w in [('Inv.št.', 14), ('Naziv', 55), ('Nabava', 20),
                         ('Nabavna vred.', 28), ('Stop.%', 14), (f'AM {leto}', 22),
                         ('Akum. AM', 22), ('Sed. vrednost', 28)]:
                pdf.cell(w, 7, h, 1, 0, 'C', True)
            pdf.ln()
            pdf.set_font('DejaVu', '', 7)
            for r in rezultati:
                pdf.cell(14, 6, str(r['inventarna_stevilka'] or ''), 1, 0, 'C')
                pdf.cell(55, 6, str(r['naziv'] or '')[:38], 1, 0, 'L')
                pdf.cell(20, 6, str(r['datum_nabave'] or ''), 1, 0, 'C')
                pdf.cell(28, 6, f"{r['nabavna_vrednost']:.2f}", 1, 0, 'R')
                pdf.cell(14, 6, f"{r['stopnja_amortizacije']:.1f}%", 1, 0, 'C')
                pdf.cell(22, 6, f"{r['amortizacija_leto']:.2f}", 1, 0, 'R')
                pdf.cell(22, 6, f"{r['akumulirana_amortizacija']:.2f}", 1, 0, 'R')
                pdf.cell(28, 6, f"{r['sedanja_vrednost']:.2f}", 1, 1, 'R')
            pdf_bytes = pdf.output()
            return Response(content=bytes(pdf_bytes), media_type="application/pdf",
                            headers={"Content-Disposition": f"attachment; filename=Register_OS_{leto}.pdf"})

        return {"leto": leto, "osnovna_sredstva": rezultati,
                "skupaj_nabavna": round(sum(r['nabavna_vrednost'] for r in rezultati), 2),
                "skupaj_am_leto": round(sum(r['amortizacija_leto'] for r in rezultati), 2),
                "skupaj_sedanja": round(sum(r['sedanja_vrednost'] for r in rezultati), 2)}
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


@app.get("/api/reports/enostavno_summary")
def get_enostavno_summary(leto: int):
    """Povzetek enostavnega knjigovodstva za dashboard (SRS 30)."""
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""SELECT COALESCE(SUM(znesek_skupaj),0) FROM dokumenti
                          WHERE tip='izdani_racuni' AND status='plačano'
                          AND strftime('%Y',COALESCE(datum_placila,datum_izdaje))=?""", (str(leto),))
        kpo_prihodki = cursor.fetchone()[0]
        cursor.execute("""SELECT COALESCE(SUM(znesek_skupaj),0) FROM dokumenti
                          WHERE tip='prejeti_racuni' AND status='plačano'
                          AND strftime('%Y',COALESCE(datum_placila,datum_izdaje))=?""", (str(leto),))
        kpo_odhodki = cursor.fetchone()[0]
        cursor.execute("""SELECT COALESCE(SUM(znesek_skupaj - COALESCE(
                          (SELECT SUM(znesek) FROM placila_povezave WHERE dokument_id=d.id),0)),0)
                          FROM dokumenti d WHERE tip='izdani_racuni' AND status!='plačano'
                          AND strftime('%Y',datum_izdaje)=?""", (str(leto),))
        terjatve_odprte = cursor.fetchone()[0]
        cursor.execute("""SELECT COALESCE(SUM(znesek_skupaj - COALESCE(
                          (SELECT SUM(znesek) FROM placila_povezave WHERE dokument_id=d.id),0)),0)
                          FROM dokumenti d WHERE tip='prejeti_racuni' AND status!='plačano'
                          AND strftime('%Y',datum_izdaje)=?""", (str(leto),))
        obveznosti_odprte = cursor.fetchone()[0]
        cursor.execute("SELECT COALESCE(SUM(trenutna_vrednost),0) FROM osnovna_sredstva WHERE aktiven=1")
        os_skupaj = cursor.fetchone()[0]
        return {
            "leto": leto,
            "kpo_prihodki": round(kpo_prihodki, 2),
            "kpo_odhodki": round(kpo_odhodki, 2),
            "kpo_poslovni_izid": round(kpo_prihodki - kpo_odhodki, 2),
            "terjatve_odprte": round(terjatve_odprte, 2),
            "obveznosti_odprte": round(obveznosti_odprte, 2),
            "os_skupaj_vrednost": round(os_skupaj, 2)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


# ==============================================================================
# FAZA 8 — Izkaz denarnih tokov (SRS 22, direktna metoda)
# ==============================================================================
@app.get("/api/reports/cash_flow")
def get_cash_flow(leto: int, format: str = "json"):
    """
    Izkaz denarnih tokov — direktna metoda (SRS 22, različica I).
    Temelji na bančnih izpiskih in kontih iz likvidacije.
    """
    conn = database.get_db()
    cursor = conn.cursor()
    try:
        # Pridobi vse postavke bančnih izpiskov za izbrano leto
        cursor.execute("""
            SELECT ip.tip_prometa, ip.znesek, ip.konto, ip.namen, ip.partner_id,
                   ig.datum
            FROM izpiski_postavke ip
            JOIN izpiski_glava ig ON ip.izpisek_id = ig.id
            WHERE strftime('%Y', ig.datum) = ?
            ORDER BY ig.datum ASC
        """, (str(leto),))
        postavke = [dict(r) for r in cursor.fetchall()]

        def seštej(tip, konto_prefix):
            """Sešteje zneske glede na tip (dobro/breme) in konto prefix."""
            return sum(
                p['znesek'] for p in postavke
                if p['tip_prometa'] == tip and p['konto'] and p['konto'].startswith(konto_prefix)
            )

        # A. POSLOVNI TOKOVI
        a_prejemki_prodaja = seštej('dobro', '12')        # Terjatve do kupcev
        a_placila_dobaviteljem = seštej('breme', '22')    # Obveznosti do dobaviteljev
        a_placila_zaposlenim = seštej('breme', '25')      # Obveznosti za plače
        a_placila_davki = seštej('breme', '26')           # Obveznosti za davke/prispevke
        a_bancni_stroski = seštej('breme', '41')          # Bančne storitve
        # Ostali poslovni (konto ne spada v nobeno drugo skupino)
        poslovni_konti = {'12', '22', '25', '26', '41', '0', '19', '29'}
        a_ostali_prejemki = sum(
            p['znesek'] for p in postavke
            if p['tip_prometa'] == 'dobro' and p['konto']
            and not any(p['konto'].startswith(k) for k in poslovni_konti)
        )
        a_ostali_odhodki = sum(
            p['znesek'] for p in postavke
            if p['tip_prometa'] == 'breme' and p['konto']
            and not any(p['konto'].startswith(k) for k in poslovni_konti)
        )
        # Nekategorizirano (prazen konto)
        nekategorizirano_dobro = sum(p['znesek'] for p in postavke
                                      if p['tip_prometa'] == 'dobro' and not p['konto'])
        nekategorizirano_breme = sum(p['znesek'] for p in postavke
                                      if p['tip_prometa'] == 'breme' and not p['konto'])
        neto_poslovanje = (a_prejemki_prodaja + a_ostali_prejemki + nekategorizirano_dobro
                           - a_placila_dobaviteljem - a_placila_zaposlenim
                           - a_placila_davki - a_bancni_stroski - a_ostali_odhodki
                           - nekategorizirano_breme)

        # B. NALOŽBENI TOKOVI (OS)
        b_nakup_os = seštej('breme', '0')
        b_prodaja_os = seštej('dobro', '0')
        neto_nalozbe = b_prodaja_os - b_nakup_os

        # C. FINANCIRANJA
        c_posojila_prejeta = seštej('dobro', '29') + seštej('dobro', '19')
        c_posojila_vracilo = seštej('breme', '29') + seštej('breme', '19')
        neto_financiranje = c_posojila_prejeta - c_posojila_vracilo

        # D, E, F — skupni tok in stanja
        skupni_neto = round(neto_poslovanje + neto_nalozbe + neto_financiranje, 2)

        # Začetno in končno stanje iz bančnih izpiskov
        cursor.execute("""
            SELECT zacetno_stanje FROM izpiski_glava
            WHERE strftime('%Y', datum) = ?
            ORDER BY datum ASC LIMIT 1
        """, (str(leto),))
        row_zac = cursor.fetchone()
        cursor.execute("""
            SELECT koncno_stanje FROM izpiski_glava
            WHERE strftime('%Y', datum) = ?
            ORDER BY datum DESC LIMIT 1
        """, (str(leto),))
        row_kon = cursor.fetchone()
        zacetno_stanje = row_zac['zacetno_stanje'] if row_zac else 0.0
        koncno_stanje = row_kon['koncno_stanje'] if row_kon else 0.0

        rezultat = {
            "leto": leto,
            "A_poslovni": {
                "prejemki_od_prodaje": round(a_prejemki_prodaja, 2),
                "placila_dobaviteljem": round(a_placila_dobaviteljem, 2),
                "placila_zaposlenim": round(a_placila_zaposlenim, 2),
                "placila_davki_prispevki": round(a_placila_davki, 2),
                "bancni_stroski": round(a_bancni_stroski, 2),
                "ostali_prejemki": round(a_ostali_prejemki, 2),
                "ostali_odhodki": round(a_ostali_odhodki, 2),
                "nekategorizirano": round(nekategorizirano_dobro - nekategorizirano_breme, 2),
                "neto": round(neto_poslovanje, 2)
            },
            "B_nalozbe": {
                "nakup_os": round(b_nakup_os, 2),
                "prodaja_os": round(b_prodaja_os, 2),
                "neto": round(neto_nalozbe, 2)
            },
            "C_financiranje": {
                "posojila_prejeta": round(c_posojila_prejeta, 2),
                "posojila_vracilo": round(c_posojila_vracilo, 2),
                "neto": round(neto_financiranje, 2)
            },
            "D_skupni_neto_tok": skupni_neto,
            "E_zacetno_stanje_denarja": round(zacetno_stanje, 2),
            "F_koncno_stanje_denarja": round(koncno_stanje, 2),
            "kontrola_ok": abs((zacetno_stanje + skupni_neto) - koncno_stanje) < 1.0,
            "opomba_nekategorizirano": (
                f"Nekategorizirane postavke: {round(nekategorizirano_dobro + nekategorizirano_breme, 2)} € "
                f"(dodelite konte v bančnih izpiskih za natančnejši izkaz)"
            ) if (nekategorizirano_dobro + nekategorizirano_breme) > 0 else ""
        }

        if format == 'pdf':
            from fpdf import FPDF
            cursor.execute("SELECT naziv FROM nastavitve WHERE id = 1")
            company = cursor.fetchone()
            pdf = FPDF()
            pdf.add_font('DejaVu', '', 'DejaVuSans.ttf')
            pdf.add_font('DejaVu', 'B', 'DejaVuSans-Bold.ttf')
            pdf.set_auto_page_break(auto=True, margin=15)
            pdf.add_page()
            pdf.set_font('DejaVu', 'B', 13)
            pdf.set_text_color(25, 42, 86)
            pdf.cell(0, 9, f"IZKAZ DENARNIH TOKOV — {leto}", ln=1, align='C')
            pdf.set_font('DejaVu', '', 9)
            pdf.set_text_color(0, 0, 0)
            if company:
                pdf.cell(0, 5, f"{company['naziv']}  |  Direktna metoda (SRS 22)", ln=1, align='C')
            pdf.ln(4)

            def sekcija(naslov, postavke_list, neto, bold_neto=True):
                pdf.set_font('DejaVu', 'B', 10)
                pdf.set_fill_color(230, 235, 255)
                pdf.cell(0, 7, naslov, ln=1, fill=True)
                pdf.set_font('DejaVu', '', 9)
                for opis, znesek, predznak in postavke_list:
                    pdf.cell(150, 6, f"  {opis}", ln=0)
                    pdf.cell(40, 6, f"{predznak}{format_money(abs(znesek))}", ln=1, align='R')
                pdf.set_font('DejaVu', 'B', 9)
                pdf.set_fill_color(210, 220, 255)
                pdf.cell(150, 7, f"  NETO {naslov.split('—')[0].strip()}", fill=True, ln=0)
                pdf.cell(40, 7, format_money(neto), fill=True, ln=1, align='R')
                pdf.ln(2)

            sekcija("A — POSLOVNE DEJAVNOSTI", [
                ("Prejemki od prodaje", rezultat['A_poslovni']['prejemki_od_prodaje'], '+'),
                ("Plačila dobaviteljem", rezultat['A_poslovni']['placila_dobaviteljem'], '−'),
                ("Plačila zaposlenim", rezultat['A_poslovni']['placila_zaposlenim'], '−'),
                ("Plačila davkov in prispevkov", rezultat['A_poslovni']['placila_davki_prispevki'], '−'),
                ("Bančni stroški", rezultat['A_poslovni']['bancni_stroski'], '−'),
                ("Ostali poslovni prejemki/odhodki (neto)", rezultat['A_poslovni']['ostali_prejemki'] - rezultat['A_poslovni']['ostali_odhodki'], ''),
            ], rezultat['A_poslovni']['neto'])

            sekcija("B — NALOŽBENE DEJAVNOSTI", [
                ("Nakup osnovnih sredstev", rezultat['B_nalozbe']['nakup_os'], '−'),
                ("Iztržek od prodaje OS", rezultat['B_nalozbe']['prodaja_os'], '+'),
            ], rezultat['B_nalozbe']['neto'])

            sekcija("C — FINANCIRANJE", [
                ("Prejeta posojila", rezultat['C_financiranje']['posojila_prejeta'], '+'),
                ("Vračila posojil", rezultat['C_financiranje']['posojila_vracilo'], '−'),
            ], rezultat['C_financiranje']['neto'])

            pdf.set_font('DejaVu', 'B', 10)
            pdf.set_fill_color(180, 200, 255)
            pdf.cell(150, 8, "D — SKUPNI NETO DENARNI TOK (A+B+C)", fill=True, ln=0)
            pdf.cell(40, 8, format_money(rezultat['D_skupni_neto_tok']), fill=True, ln=1, align='R')
            pdf.cell(150, 7, "E — Začetno stanje denarja", ln=0)
            pdf.cell(40, 7, format_money(rezultat['E_zacetno_stanje_denarja']), ln=1, align='R')
            pdf.set_fill_color(160, 200, 160)
            pdf.cell(150, 8, "F — Končno stanje denarja (E+D)", fill=True, ln=0)
            pdf.cell(40, 8, format_money(rezultat['F_koncno_stanje_denarja']), fill=True, ln=1, align='R')

            pdf_bytes = pdf.output()
            return Response(content=bytes(pdf_bytes), media_type="application/pdf",
                            headers={"Content-Disposition": f"attachment; filename=CashFlow_{leto}.pdf"})

        return rezultat
    except Exception as e:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()



@app.get("/api/osm/geocode")
def osm_geocode(q: str):
    import requests
    import time
    # Prevent exceeding 1 req/sec limit on backend
    time.sleep(1.1)
    headers = {"User-Agent": "EnterPlan-App/1.0 (sim@83.si)"}
    try:
        url = f"https://nominatim.openstreetmap.org/search?format=json&q={q}&limit=1&email=sim@83.si"
        r = requests.get(url, headers=headers, timeout=10)
        if r.status_code == 200:
            return r.json()
        return {"error": f"Status {r.status_code}: {r.text}"}
    except Exception as e:
        return {"error": str(e)}

@app.get("/api/osm/route")
def osm_route(lon1: float, lat1: float, lon2: float, lat2: float):
    import requests
    try:
        url = f"https://router.project-osrm.org/route/v1/driving/{lon1},{lat1};{lon2},{lat2}?overview=false"
        r = requests.get(url, timeout=10)
        if r.status_code == 200:
            return r.json()
        return {"error": f"Status {r.status_code}: {r.text}"}
    except Exception as e:
        return {"error": str(e)}

if __name__ == "__main__":
    import os
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
