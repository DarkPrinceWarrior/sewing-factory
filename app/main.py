from calendar import monthrange
from contextlib import asynccontextmanager, closing
from datetime import date
from io import BytesIO
from typing import Annotated, Literal
from urllib.parse import quote
import hashlib
import os
import secrets
import sqlite3
import time

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openpyxl import Workbook
from openpyxl.styles import Border, Font, PatternFill, Side
from starlette.datastructures import MutableHeaders

from . import operations as ops, read_model as read, schemas as model
from .db import ROOT, SCHEMA, connect, migrate, now, password_hash, password_matches, record, records, matches_search, to_units, today, transaction
from .seed import seed


@asynccontextmanager
async def lifespan(_app):
    with closing(connect()) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        with transaction(db):
            migrate(db)
            seed(db)
    yield


class PWAHeadersMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                if path.startswith("/api/"):
                    headers.setdefault("cache-control", "no-store")
                elif status == 200:
                    if path == "/sw.js":
                        headers["content-type"] = "application/javascript; charset=utf-8"
                        headers["cache-control"] = "no-cache"
                        headers["service-worker-allowed"] = "/"
                    elif path == "/manifest.webmanifest":
                        headers["content-type"] = "application/manifest+json; charset=utf-8"
                        headers["cache-control"] = "no-cache"
                    elif path.startswith("/assets/"):
                        headers["cache-control"] = "public, max-age=31536000, immutable"
                    elif path.startswith("/icons/"):
                        headers["cache-control"] = "public, max-age=86400"
                    elif path in ("/", "/index.html"):
                        headers["cache-control"] = "no-cache"
            await send(message)

        await self.app(scope, receive, send_wrapper)


app = FastAPI(title="Швейная фабрика", lifespan=lifespan)
app.add_middleware(PWAHeadersMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=500)
COOKIE = "factory_session"
SESSION_TTL = 60*60*24*7
Date = date | None
DocKind = Literal["report","receipt","transfer","sale"]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=100000)]


@app.exception_handler(ops.RuleViolation)
async def invalid_rule(_request, e):
    return JSONResponse({"detail":e.message},status_code=e.status)


@app.exception_handler(sqlite3.IntegrityError)
async def constraint_error(_request, _error):
    return JSONResponse({"detail":"Такая запись уже существует или связана с проведённым документом."}, status_code=409)


def get_db():
    with closing(connect()) as db:
        yield db


DB = Annotated[sqlite3.Connection, Depends(get_db)]


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def current_user(request: Request, db: DB):
    token = request.cookies.get(COOKIE,"")
    identity = record(db,"""
        SELECT u.id,u.name,u.email,u.role,u.staff_id,p.stage staff_stage,g.warehouse_id,w.city,w.name warehouse_name,
               COALESCE(w.isolated,0) warehouse_isolated
        FROM sessions s JOIN users u ON u.id=s.user_id
          LEFT JOIN grants g ON g.user_id=u.id LEFT JOIN warehouses w ON w.id=g.warehouse_id
          LEFT JOIN staff p ON p.id=u.staff_id
        WHERE s.digest=? AND s.expires>? AND (p.id IS NULL OR p.active=1)""",
        (digest(token),int(time.time()))) if token else None
    if not identity:
        raise HTTPException(401,"Войдите в рабочее пространство")
    if identity["role"]=="regional" and (not identity["warehouse_id"] or (identity["staff_id"] and identity["staff_stage"]!="warehouse")):
        raise HTTPException(403,"Доступ к складу не назначен")
    return {**identity,"warehouse_isolated":bool(identity["warehouse_isolated"]),"role_name":read.ROLE_NAMES[identity["role"]]}


User = Annotated[dict, Depends(current_user)]

_ISOLATED_STAFF_FILTER = """
    NOT EXISTS (
        SELECT 1 FROM users u JOIN grants g ON g.user_id=u.id JOIN warehouses w ON w.id=g.warehouse_id
        WHERE u.staff_id=staff.id AND w.isolated=1
    )
"""


def _staff_has_isolated_grant(db, staff_id):
    return bool(record(db, """
        SELECT 1 FROM users u JOIN grants g ON g.user_id=u.id JOIN warehouses w ON w.id=g.warehouse_id
        WHERE u.staff_id=? AND w.isolated=1
    """, (staff_id,)))


def allow(user,*roles):
    if user["role"] not in roles:
        raise HTTPException(403,"Недостаточно прав для этого действия")


def is_secure_cookie(request: Request):
    return (
        os.environ.get("COOKIE_SECURE", "").lower() == "true"
        or request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"
    )


def set_cookie(request,response,token):
    response.set_cookie(COOKIE,token,max_age=SESSION_TTL,httponly=True,samesite="strict",secure=is_secure_cookie(request),path="/")


@app.get("/api/health")
def health(db: DB):
    return {"status":"ok","date":today()}


_LOGIN_WINDOW = 300
_LOGIN_MAX_ATTEMPTS = 20
_login_failures: dict[tuple[str, str], list[float]] = {}


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


@app.post("/api/login")
def login(data: model.Login, request: Request, response: Response, db: DB):
    email=data.email.strip().lower()
    key=(_client_ip(request), email)
    now_mono=time.monotonic()
    cutoff=now_mono - _LOGIN_WINDOW
    attempts=[ts for ts in _login_failures.get(key, ()) if ts > cutoff]
    if attempts:
        _login_failures[key]=attempts
    else:
        _login_failures.pop(key, None)
    if len(attempts) >= _LOGIN_MAX_ATTEMPTS:
        raise HTTPException(429,"Слишком много попыток входа. Попробуйте через несколько минут")
    u=record(db,"""SELECT u.*,p.active,p.stage staff_stage,g.warehouse_id FROM users u LEFT JOIN staff p ON u.staff_id=p.id
                   LEFT JOIN grants g ON g.user_id=u.id WHERE email=?""",(email,))
    if not u or not password_matches(data.password,u["password"]) or u["active"]==0:
        attempts.append(now_mono)
        _login_failures[key]=attempts
        raise HTTPException(401,"Неверная почта или пароль")
    _login_failures.pop(key, None)
    if u["role"]=="regional" and (not u["warehouse_id"] or (u["staff_id"] and u["staff_stage"]!="warehouse")):
        raise HTTPException(403,"Доступ к складу не назначен")
    token=secrets.token_urlsafe(32)
    with transaction(db):
        db.execute("DELETE FROM sessions WHERE expires<=?",(int(time.time()),))
        db.execute("INSERT INTO sessions VALUES(?,?,?)",(digest(token),u["id"],int(time.time())+SESSION_TTL))
    set_cookie(request,response,token)
    return {"ok":True}


@app.post("/api/logout")
def logout(request: Request, response: Response, db: DB):
    token=request.cookies.get(COOKIE,"")
    if token:
        with transaction(db):
            db.execute("DELETE FROM sessions WHERE digest=?",(digest(token),))
    response.delete_cookie(COOKIE,path="/",httponly=True,samesite="strict",secure=is_secure_cookie(request))
    return {"ok":True}


@app.post("/api/password")
def change_password(payload: model.Password, request: Request, response: Response, db: DB, user: User):
    token=secrets.token_urlsafe(32)
    with transaction(db):
        u=ops.required(db,"users",user["id"])
        if not password_matches(payload.old,u["password"]):
            raise HTTPException(422,"Текущий пароль указан неверно")
        db.execute("UPDATE users SET password=? WHERE id=?",(password_hash(payload.new),user["id"]))
        db.execute("DELETE FROM sessions WHERE user_id=?",(user["id"],))
        db.execute("INSERT INTO sessions VALUES(?,?,?)",(digest(token),user["id"],int(time.time())+SESSION_TTL))
    set_cookie(request,response,token)
    return {"ok":True}


@app.get("/api/workspace")
def workspace(db: DB, user: User):
    info={"user":user,"today":today(),"warehouses":read.warehouse_summary(db,user)}
    if user["role"]=="regional":
        if user["warehouse_isolated"]:
            info["items"]=records(
                db,
                """SELECT id,kind,name,size,sku,unit,price,category,isolated_warehouse_id
                   FROM items WHERE kind='product' AND (isolated_warehouse_id IS NULL OR isolated_warehouse_id=?)
                   ORDER BY id""",
                (user["warehouse_id"],),
            )
        else:
            info["items"]=records(
                db,
                """SELECT id,kind,name,size,sku,unit,price,category,isolated_warehouse_id
                   FROM items WHERE kind='product' AND isolated_warehouse_id IS NULL
                   ORDER BY id""",
            )
        return info
    if user["role"] != "master":
        info["in_transit"]=record(db,"""
          SELECT COUNT(DISTINCT d.id) documents,COALESCE(SUM(l.quantity),0) quantity
          FROM documents d JOIN lines l ON l.doc_id=d.id
          JOIN warehouses tw ON tw.id=d.target_id
          WHERE d.kind='transfer' AND d.status='in_transit' AND tw.isolated=0
        """)
    info.update({"items":records(db,"""SELECT i.*,(SELECT MAX(version) FROM specs s WHERE s.product_id=i.id) version
             FROM items i WHERE i.isolated_warehouse_id IS NULL ORDER BY i.id"""),"specs":read.catalog_specs(db),
                 "staff":records(db,f"SELECT * FROM staff WHERE {_ISOLATED_STAFF_FILTER} ORDER BY name"),
                 "settings":dict(db.execute("SELECT key,value FROM settings WHERE key!='seeded'").fetchall())})
    return info


@app.put("/api/settings")
def update_settings(data: model.SettingsUpdate, db: DB, user: User):
    allow(user,"admin","accountant")
    with transaction(db):
        if data.loader_rate is not None:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('loader_rate',?)",(str(to_units(data.loader_rate,100)),))
    return dict(db.execute("SELECT key,value FROM settings WHERE key!='seeded'").fetchall())


@app.get("/api/overview")
def overview(db: DB, user: User, day: Date=None):
    allow(user,"admin","accountant","master")
    return read.overview(db,user,str(day or today()))


@app.get("/api/documents/{kind}")
def documents(kind: DocKind, db: DB, user: User, start: Date=None, end: Date=None,
              stage:str="", status:str="", warehouse:int=0, search:Annotated[str,Query(max_length=100)]="",
              limit:Limit=15,offset:Offset=0,xlsx:bool=False):
    q=read.list_documents(db,user,kind,str(start or ""),str(end or ""),stage,status,warehouse,search,0 if xlsx else limit,offset)
    if xlsx:
        headers=["Документ","Дата","Статус","Автор"]
        if kind=="report":
            title="Отчёты за смену"
            headers+=["Этап","Выработка, компл.","Начислено, ₽"]
            extra=lambda d: [read.STAGE_NAME[d["stage"]],d["quantity"]/1000,d["wages"]/100 if d["status"]!="draft" else None]
        elif kind=="receipt":
            title="Поступления сырья"
            headers+=["Поставщик","Накладная","Сумма, ₽"]
            extra=lambda d: [d["supplier"],d["reference"],d["total"]/100]
        elif kind=="transfer":
            title="Складские перемещения"
            headers+=["Отправитель","Город назначения","Комплектов","Сумма, ₽"]
            extra=lambda d: [d["source_city"],d["target_city"],d["quantity"]/1000,d["total"]/100]
        else:
            title="Продажи"
            headers+=["Город","Комплектов","Сумма, ₽"]
            extra=lambda d: [d["source_city"],d["quantity"]/1000,d["total"]/100]
        return export_xlsx(title,headers,
            [[d["code"],d["date"],read.STATUS.get(d["status"],d["status"]),d["author"],*extra(d)] for d in q["rows"]])
    return q


@app.get("/api/document/{doc_id}")
def document(doc_id: int, db: DB, user: User):
    return read.detail(db,user,doc_id)


@app.post("/api/reports")
def create_report(data: model.Report, db: DB, user: User, post:bool=False):
    allow(user,"admin","accountant","master")
    with transaction(db):
        doc=ops.save_report(db,data,user["id"],role=user["role"])
        if post:
            ops.post_report(db,doc,user["id"])
    return read.detail(db,user,doc)


@app.put("/api/reports/{doc_id}")
def update_report(doc_id:int,data:model.Report,db:DB,user:User,post:bool=False):
    allow(user,"admin","accountant","master")
    with transaction(db):
        ops.save_report(db,data,user["id"],doc_id,role=user["role"])
        if post:
            ops.post_report(db,doc_id,user["id"])
    return read.detail(db,user,doc_id)


@app.post("/api/reports/preview")
def preview_report(data: model.Report, db: DB, user: User):
    allow(user,"admin","accountant","master")
    with transaction(db):
        db.execute("SAVEPOINT preview")
        try:
            doc=ops.save_report(db,data,user["id"],role=user["role"])
            return read.detail(db,user,doc)
        finally:
            db.execute("ROLLBACK TO preview")
            db.execute("RELEASE preview")


@app.post("/api/reports/{doc_id}/correct")
def correct_report(doc_id:int,data:model.Correction,db:DB,user:User):
    allow(user,"admin","accountant")
    with transaction(db):
        result=ops.correct_report(db,doc_id,user["id"],data.reason.strip())
    return read.detail(db,user,result)


@app.get("/api/warehouses/{warehouse_id}")
def warehouse(warehouse_id:int,db:DB,user:User,search:Annotated[str,Query(max_length=100)]="",xlsx:bool=False):
    data=read.stocks(db,user,warehouse_id)
    if search:
        data["rows"]=[r for r in data["rows"] if matches_search(search,r["name"],r["size"],r["sku"],r["category"])]
    if xlsx:
        regional=user["role"]=="regional"
        return export_xlsx("Остатки — "+data["warehouse"]["city"],
            ["Код","Наименование","Размер","Единица","На начало дня","Поступило сегодня","Выбыло сегодня","Остаток",
             "Розничная цена, ₽" if regional else "Учётная стоимость, ₽"],
            [[r["sku"],r["name"],r["size"],r["unit"],(r["quantity"]-r["incoming"]+r["outgoing"])/1000,r["incoming"]/1000,
              r["outgoing"]/1000,r["quantity"]/1000,(r["price"] if regional else r["value"])/100] for r in data["rows"]])
    return data


@app.get("/api/warehouses/{warehouse_id}/movements")
def warehouse_movements(warehouse_id:int,db:DB,user:User,start:Date=None,end:Date=None,item:int=0,
                        search:Annotated[str,Query(max_length=100)]="",limit:Limit=20,offset:Offset=0,xlsx:bool=False):
    data=read.warehouse_history(db,user,warehouse_id,str(start or ""),str(end or ""),item,0 if xlsx else limit,offset,search)
    if xlsx:
        regional=user["role"]=="regional"
        headers=["Документ","Время","Товар","Размер","Единица","Приход","Расход"]
        if not regional:
            headers.append("Стоимость движения, ₽")
        rows=[[r["code"],r["happened_at"],r["name"],r["size"],r["unit"],
               max(0,r["quantity"])/1000,max(0,-r["quantity"])/1000,
               *([] if regional else [r["value"]/100])] for r in data["rows"]]
        return export_xlsx("Складские движения — "+data["warehouse"]["city"],headers,rows)
    return data


@app.post("/api/warehouses")
def add_warehouse(data:model.Warehouse,db:DB,user:User):
    allow(user,"admin")
    with transaction(db):
        i=db.execute("INSERT INTO warehouses(name,city,address,kind) VALUES(?,?,?,'regional')",
            (data.name.strip(),data.city.strip(),data.address.strip())).lastrowid
    return ops.required(db,"warehouses",i)


@app.get("/api/access")
def get_access(db:DB,user:User):
    allow(user,"admin")
    return records(db,"""
        SELECT p.id staff_id,p.name,p.position,p.active,u.id user_id,u.email,g.warehouse_id,g.granted_at,w.city,
               COALESCE(u.role,'') role
        FROM staff p LEFT JOIN users u ON u.staff_id=p.id LEFT JOIN grants g ON g.user_id=u.id
        LEFT JOIN warehouses w ON w.id=g.warehouse_id
        WHERE p.stage='warehouse' AND COALESCE(w.isolated,0)=0 ORDER BY p.name
    """)


@app.put("/api/access")
def grant_access(data:model.Access,db:DB,user:User):
    allow(user,"admin")
    with transaction(db):
        w=ops.required(db,"warehouses",data.warehouse_id)
        p=ops.required(db,"staff",data.staff_id)
        if w["isolated"] or _staff_has_isolated_grant(db, p["id"]):
            raise HTTPException(403,"Доступ к изолированному складу недоступен из Иваново")
        if w["kind"]!="regional" or not p["active"] or p["stage"]!="warehouse":
            raise HTTPException(422,"Выберите действующего кладовщика и региональный склад")
        account=record(db,"SELECT id,role FROM users WHERE staff_id=?",(p["id"],))
        if not account:
            if not (data.email and data.password):
                raise HTTPException(422,"Укажите почту и пароль для новой учётной записи")
            uid=db.execute("INSERT INTO users(name,email,password,role,staff_id) VALUES(?,?,?,'regional',?)",
                (p["name"],data.email.strip().lower(),password_hash(data.password),p["id"])).lastrowid
        else:
            if account["role"]!="regional":
                raise HTTPException(422,"Эта учётная запись имеет другую роль")
            uid=account["id"]
        db.execute("""INSERT INTO grants VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
            warehouse_id=excluded.warehouse_id,granted_at=excluded.granted_at,granted_by=excluded.granted_by""",
            (uid,w["id"],now(),user["id"]))
        db.execute("DELETE FROM sessions WHERE user_id=?",(uid,))
    return {"ok":True}


@app.delete("/api/access/{staff_id}")
def revoke_access(staff_id:int,db:DB,user:User):
    allow(user,"admin")
    with transaction(db):
        if _staff_has_isolated_grant(db, staff_id):
            raise HTTPException(403,"Доступ к изолированному складу недоступен из Иваново")
        account=record(db,"SELECT id FROM users WHERE staff_id=? AND role='regional'",(staff_id,))
        if not account:
            raise HTTPException(404,"Доступ не найден")
        db.execute("DELETE FROM grants WHERE user_id=?",(account["id"],))
        db.execute("DELETE FROM sessions WHERE user_id=?",(account["id"],))
    return {"ok":True}


@app.post("/api/receipts")
def receipt(data:model.Receipt,db:DB,user:User,post:bool=True):
    allow(user,"admin","accountant")
    with transaction(db):
        d=ops.save_receipt(db,data,user["id"],post=post)
    return read.detail(db,user,d)


@app.put("/api/receipts/{doc_id}")
def update_receipt(doc_id:int,data:model.Receipt,db:DB,user:User,post:bool=False):
    allow(user,"admin","accountant")
    with transaction(db):
        d=ops.save_receipt(db,data,user["id"],doc_id=doc_id,post=post)
    return read.detail(db,user,d)


@app.post("/api/transfers")
def new_transfer(data:model.Transfer,db:DB,user:User):
    allow(user,"admin","accountant")
    with transaction(db):
        ops.check_period(db,data.date)
        d=ops.save_transfer(db,data,user["id"])
    return read.detail(db,user,d)


@app.put("/api/transfers/{doc_id}")
def change_transfer(doc_id:int,data:model.Transfer,db:DB,user:User):
    allow(user,"admin","accountant")
    with transaction(db):
        ops.check_period(db,data.date)
        ops.save_transfer(db,data,user["id"],doc_id)
    return read.detail(db,user,doc_id)


@app.post("/api/transfers/{doc_id}/send")
def send_transfer(doc_id:int,db:DB,user:User,data:model.Transfer | None=None):
    allow(user,"admin","accountant")
    with transaction(db):
        if data is not None:
            ops.check_period(db,data.date)
            ops.save_transfer(db,data,user["id"],doc_id)
        ops.send_transfer(db,doc_id,user["id"])
    return read.detail(db,user,doc_id)


@app.post("/api/transfers/{doc_id}/receive")
def receive_transfer(doc_id:int,db:DB,user:User):
    allow(user,"regional")
    with transaction(db):
        doc=ops.get_document(db,doc_id,"transfer")
        read.guard_document(user,doc,db)
        ops.receive_transfer(db,doc_id,user["id"])
    return read.detail(db,user,doc_id)


@app.post("/api/materials")
def add_material(data:model.RawMaterial,db:DB,user:User):
    allow(user,"admin","accountant")
    with transaction(db):
        sku=data.sku.strip()
        if not sku:
            seq=db.execute("SELECT COUNT(*)+1 FROM items WHERE kind='raw'").fetchone()[0]
            while True:
                candidate=f"RAW-{seq:03}"
                if not record(db,"SELECT 1 FROM items WHERE sku=?",(candidate,)):
                    sku=candidate
                    break
                seq+=1
        elif record(db,"SELECT 1 FROM items WHERE sku=?",(sku,)):
            raise HTTPException(409,"Материал с таким артикулом уже существует")
        item_id=db.execute(
            "INSERT INTO items(kind,sku,name,size,unit,category,price) VALUES('raw',?,?,'',?,?,?)",
            (sku,data.name.strip(),data.unit,data.category.strip(),to_units(data.price,100)),
        ).lastrowid
    return ops.required(db,"items",item_id)


@app.post("/api/regional/products")
def add_regional_product(data:model.RegionalProduct,db:DB,user:User):
    allow(user,"regional")
    if not user["warehouse_isolated"]:
        raise HTTPException(403,"Недостаточно прав для этого действия")
    if data.price<=0:
        raise HTTPException(422,"Укажите розничную цену больше нуля")
    category=data.category.strip() or "Постельное бельё"
    with transaction(db):
        sku=data.sku.strip()
        if not sku:
            seq=db.execute(
                "SELECT COUNT(*)+1 FROM items WHERE isolated_warehouse_id=?",
                (user["warehouse_id"],),
            ).fetchone()[0]
            while True:
                candidate=f"MSK-{seq:03}"
                if not record(db,"SELECT 1 FROM items WHERE sku=?",(candidate,)):
                    sku=candidate
                    break
                seq+=1
        elif record(db,"SELECT 1 FROM items WHERE sku=?",(sku,)):
            raise HTTPException(409,"Изделие с таким артикулом уже существует")
        item_id=db.execute(
            """INSERT INTO items(kind,sku,name,size,unit,category,price,isolated_warehouse_id)
               VALUES('product',?,?,?,'компл.',?,?,?)""",
            (sku,data.name.strip(),data.size.strip(),category,to_units(data.price,100),user["warehouse_id"]),
        ).lastrowid
    return ops.required(db,"items",item_id)


@app.post("/api/regional/intake")
def regional_intake(data:model.RegionalIntake,db:DB,user:User):
    allow(user,"regional")
    if not user["warehouse_isolated"]:
        raise HTTPException(403,"Недостаточно прав для этого действия")
    with transaction(db):
        doc=ops.save_regional_intake(db,data,user["id"],user["warehouse_id"])
    return read.detail(db,user,doc)


@app.post("/api/sales")
def add_sale(data:model.Sale,db:DB,user:User):
    allow(user,"regional","admin","accountant")
    if user["role"]=="regional":
        if data.warehouse_id is not None and data.warehouse_id!=user["warehouse_id"]:
            raise HTTPException(403,"Продажа доступна только на вашем складе")
        warehouse_id=user["warehouse_id"]
    else:
        warehouse_id=data.warehouse_id or ops.WAREHOUSES["finished"]
        place=ops.required(db,"warehouses",warehouse_id)
        if place["isolated"]:
            raise HTTPException(404,"Склад не найден")
    with transaction(db):
        doc=ops.save_sale(db,data,user["id"],warehouse_id)
    return read.detail(db,user,doc)


@app.get("/api/sales-summary")
def sales_summary(db:DB,user:User,start:Date=None,end:Date=None,warehouse:int=0,search:Annotated[str,Query(max_length=100)]=""):
    allow(user,"admin","accountant","regional")
    return read.sales_summary(db,user,str(start or ""),str(end or ""),warehouse,search)


@app.get("/api/catalog")
def list_catalog(db:DB,user:User):
    allow(user,"admin","accountant","master")
    specs=read.catalog_specs(db)
    by_product={}
    for s in specs:
        by_product.setdefault(s["product_id"],[]).append(s)
    items=records(db,"""SELECT i.*,(SELECT MAX(version) FROM specs s WHERE s.product_id=i.id) version
        FROM items i WHERE i.kind='product' AND i.isolated_warehouse_id IS NULL ORDER BY i.id""")
    for item in items:
        item["specs"]=by_product.get(item["id"],[])
    return {"items":items,"specs":specs}


@app.get("/api/catalog/{item_id}")
def product(item_id:int,db:DB,user:User):
    allow(user,"admin","accountant","master")
    item=ops.required(db,"items",item_id)
    if item["kind"]!="product" or item["isolated_warehouse_id"] is not None:
        raise HTTPException(404,"Изделие не найдено")
    versions=records(db,"SELECT id,product_id,version,effective,COALESCE(NULLIF(name,''), 'Спецификация ' || version) name FROM specs WHERE product_id=? ORDER BY version DESC",(item_id,))
    for v in versions:
        v["norms"]=records(db,"SELECT n.*,i.name,i.sku,i.unit FROM norms n JOIN items i ON i.id=n.item_id WHERE n.spec_id=? ORDER BY stage,i.id",(v["id"],))
        v["rates"]=dict(db.execute("SELECT stage,amount FROM rates WHERE spec_id=?",(v["id"],)).fetchall())
    return {"item":item,"versions":versions}


@app.post("/api/catalog")
def add_product(data:model.Product,db:DB,user:User):
    allow(user,"admin","accountant")
    if data.price<=0:
        raise HTTPException(422,"Укажите розничную цену больше нуля")
    with transaction(db):
        i=db.execute("INSERT INTO items(kind,sku,name,size,unit,category,price) VALUES('product',?,?,?,'компл.',?,?)",
            (data.sku.strip(),data.name.strip(),data.size.strip(),data.category.strip(),to_units(data.price,100))).lastrowid
        ops.save_recipe(db,i,data)
    return {"id":i}


@app.post("/api/catalog/{item_id}/versions")
def add_version(item_id:int,data:model.Recipe,db:DB,user:User):
    allow(user,"admin","accountant")
    with transaction(db):
        recipe=ops.save_recipe(db,item_id,data)
    return {"id":recipe}


@app.get("/api/staff")
def list_staff(db:DB,user:User):
    allow(user,"admin","accountant","master")
    return records(db,f"SELECT * FROM staff WHERE {_ISOLATED_STAFF_FILTER} ORDER BY name")


@app.post("/api/staff")
def add_staff(data:model.Staff,db:DB,user:User):
    allow(user,"admin","accountant")
    with transaction(db):
        ops.past_day(data.hired_on)
        travel_amount=to_units(data.travel_amount,100)
        monthly_salary=to_units(data.monthly_salary,100) if data.pay_type=="salary" else 0
        i=db.execute("""INSERT INTO staff(name,stage,position,hired_on,active,travel_eligible,travel_amount,pay_type,monthly_salary)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (data.name.strip(),data.stage,data.position.strip(),str(data.hired_on),data.active,1 if data.travel_eligible else 0,
             travel_amount,data.pay_type,monthly_salary)).lastrowid
    return {"id":i}


@app.put("/api/staff/{staff_id}")
def update_staff(staff_id:int,data:model.Staff,db:DB,user:User):
    allow(user,"admin","accountant")
    with transaction(db):
        ops.required(db,"staff",staff_id)
        if _staff_has_isolated_grant(db, staff_id):
            raise HTTPException(403,"Сотрудник изолированного склада недоступен для редактирования")
        ops.past_day(data.hired_on)
        name=data.name.strip()
        travel_amount=to_units(data.travel_amount,100)
        monthly_salary=to_units(data.monthly_salary,100) if data.pay_type=="salary" else 0
        db.execute("""UPDATE staff SET name=?,stage=?,position=?,hired_on=?,active=?,travel_eligible=?,travel_amount=?,
            pay_type=?,monthly_salary=? WHERE id=?""",
            (name,data.stage,data.position.strip(),str(data.hired_on),data.active,1 if data.travel_eligible else 0,
             travel_amount,data.pay_type,monthly_salary,staff_id))
        db.execute("UPDATE users SET name=? WHERE staff_id=?",(name,staff_id))
        if not data.active:
            db.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE staff_id=?)",(staff_id,))
        if data.stage!="warehouse":
            db.execute("DELETE FROM grants WHERE user_id IN (SELECT id FROM users WHERE staff_id=? AND role='regional')",(staff_id,))
            db.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE staff_id=? AND role='regional')",(staff_id,))
    return {"id":staff_id}


@app.get("/api/staff/{staff_id}")
def staff(staff_id:int,db:DB,user:User,start:Date=None,end:Date=None,xlsx:bool=False):
    allow(user,"admin","accountant","master")
    current=today()
    p=ops.required(db,"staff",staff_id)
    if _staff_has_isolated_grant(db, staff_id):
        raise HTTPException(404,"Сотрудник не найден")
    if user["role"]=="master":
        if xlsx:
            allow(user,"admin","accountant")
        return {"staff":p,"rows":[],"hourly_rows":[],"summary":None}
    s=str(start or current[:7]+"-01")
    e=str(end or current)
    hist=read.staff_history(db,staff_id,s,e)
    hourly=read.staff_hourly_history(db,staff_id,s,e)
    summary_rows=read.payroll(db,s,e,staff=staff_id,include_zero=True)
    summary=summary_rows[0] if summary_rows else None
    if xlsx:
        excel_rows=[[r["date"],r["code"],r["name"],r["size"],r["quantity"]/1000,r["rate"]/100,r["amount"]/100] for r in hist]
        for h in hourly:
            excel_rows.append([h["date"],h["code"],"Грузчик (почасовая)",f"{h['minutes']} мин",round(h["minutes"]/60,2),h["hourly_rate"]/100,h["amount"]/100])
        if summary and summary.get("salary_amount",0) > 0:
            excel_rows.append([s[:7],"Оклад","Оклад за месяц","—",1,summary["salary_amount"]/100,summary["salary_amount"]/100])
        excel_rows.sort(key=lambda row: (row[0], row[1]), reverse=True)
        return export_xlsx("Начисления сотрудника",["Дата","Документ","Изделие / работа","Размер / время","Количество","Расценка, ₽","Начислено, ₽"],excel_rows)
    return {"staff":p,"rows":hist,"hourly_rows":hourly,"summary":summary}


@app.get("/api/payroll")
def payroll(db:DB,user:User,start:Date=None,end:Date=None,stage:str="",
            search:Annotated[str,Query(max_length=100)]="",xlsx:bool=False):
    allow(user,"admin","accountant")
    current=today()
    s=str(start or current[:7]+"-01")
    e=str(end or current)
    data=read.payroll(db,s,e,stage)
    if search:
        data=[r for r in data if matches_search(search,r["name"],r["position"])]
    if xlsx:
        headers=["Сотрудник","Начисление, ₽","Проезд, ₽","Долг, ₽","Аванс, ₽","НДФЛ, ₽","Итого, ₽"]
        rows=[[r["name"],r["accrual"]/100,r["travel"]/100,r["debt"]/100,r["advance"]/100,r["ndfl"]/100,r["net_total"]/100] for r in data]
        book=workbook_sheet("Ведомость",headers,rows)
        ws=book.active
        totals=[
            "Итого",
            sum(r["accrual"] for r in data)/100,
            sum(r["travel"] for r in data)/100,
            sum(r["debt"] for r in data)/100,
            sum(r["advance"] for r in data)/100,
            sum(r["ndfl"] for r in data)/100,
            sum(r["net_total"] for r in data)/100,
        ]
        ws.append(totals)
        total_row=ws.max_row
        top_border=Border(top=Side(style="thin",color="6F38E9"))
        for row_idx in range(2, total_row+1):
            for col_idx in range(2, 8):
                ws.cell(row=row_idx,column=col_idx).number_format="#,##0.00"
        for cell in ws[total_row]:
            cell.font=Font(bold=True)
            cell.fill=PatternFill("solid",fgColor="F3EEFF")
            cell.border=top_border
        ws.auto_filter.ref=f"A1:G{max(1,total_row-1)}"
        for col in ws.columns:
            letter=col[0].column_letter
            longest=max(len(f"{c.value:,.2f}") if isinstance(c.value,(int,float)) else len(str(c.value or "")) for c in col)
            ws.column_dimensions[letter].width=min(38,max(16,longest+4))
        return send_book(book,f"Ведомость зарплаты — {s[:7]}")
    return data


@app.put("/api/payroll/adjustments")
def save_payroll_adjustment(data:model.PayrollAdjustment,db:DB,user:User):
    allow(user,"admin","accountant")
    with transaction(db):
        ops.required(db,"staff",data.staff_id)
        if _staff_has_isolated_grant(db, data.staff_id):
            raise HTTPException(404,"Сотрудник не найден")
        salary=to_units(data.salary,100) if data.salary is not None else None
        travel=to_units(data.travel,100) if data.travel is not None else None
        debt=to_units(data.debt,100)
        advance=to_units(data.advance,100)
        ndfl=to_units(data.ndfl,100)
        db.execute("""
            INSERT INTO payroll_adjustments(month,staff_id,salary,travel,debt,advance,ndfl,memo,updated_at,updated_by)
            VALUES(?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(month,staff_id) DO UPDATE SET
              salary=excluded.salary,travel=excluded.travel,debt=excluded.debt,advance=excluded.advance,ndfl=excluded.ndfl,
              memo=excluded.memo,updated_at=excluded.updated_at,updated_by=excluded.updated_by
        """,(data.month,data.staff_id,salary,travel,debt,advance,ndfl,data.memo,now(),user["id"]))
    y,m=map(int,data.month.split("-"))
    rows=read.payroll(db,f"{data.month}-01",f"{data.month}-{monthrange(y,m)[1]:02d}",staff=data.staff_id,include_zero=True)
    return rows[0]


@app.get("/api/month")
def month(db:DB,user:User,month:Annotated[str,Query(pattern=r"^20\d\d-(0[1-9]|1[0-2])$")],xlsx:bool=False):
    allow(user,"admin","accountant")
    data=read.month_summary(db,month)
    if xlsx:
        rows=[[r["name"],r["opening"]/1000,r["incoming"]/1000,r["outgoing"]/1000,r["closing"]/1000] for r in data["flows"]]
        book=workbook_sheet("Выпуск и остатки",["Склад","На начало","Приход","Расход","На конец"],rows)
        page=book.create_sheet("Себестоимость")
        page.append(["Статья","Сумма, ₽"])
        for label,key in [("НЗП на начало","opening"),("Материалы","material"),("Сдельные начисления","wages"),("Прочие затраты","overhead"),("НЗП на конец","closing"),("Себестоимость выпуска","total")]:
            page.append([label,data[key]/100])
        return send_book(book,"Итоги месяца — "+month)
    return data


def workbook_sheet(title,headers,rows):
    wb=Workbook()
    ws=wb.active
    ws.title=title
    ws.append(headers)
    for col in ws[1]:
        col.fill=PatternFill("solid",fgColor="6F38E9")
        col.font=Font(color="FFFFFF",bold=True)
        ws.column_dimensions[col.column_letter].width=min(36,max(19,len(str(col.value))+4))
    for row in rows:
        ws.append(row)
        for cell in ws[ws.max_row]:
            if isinstance(cell.value,str):
                cell.data_type="s"
    ws.freeze_panes="A2"
    ws.auto_filter.ref=ws.dimensions
    return wb


def send_book(book,filename):
    output=BytesIO()
    book.save(output)
    output.seek(0)
    return StreamingResponse(output,media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":f"attachment; filename=export.xlsx; filename*=UTF-8''{quote(filename+'.xlsx',safe='')}"})


def export_xlsx(filename,headers,rows):
    return send_book(workbook_sheet("Реестр",headers,rows),filename)


dist=ROOT / "dist"
public_dir=ROOT / "web" / "public"


def _resolve_static_file(*parts):
    for base in (dist, public_dir):
        candidate = (base.joinpath(*parts)).resolve()
        if candidate.is_relative_to(base.resolve()) and candidate.is_file():
            return candidate
    return None


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    target = _resolve_static_file("sw.js")
    if not target:
        raise HTTPException(404, "Service worker not found")
    return FileResponse(
        target,
        media_type="application/javascript; charset=utf-8",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


@app.get("/manifest.webmanifest", include_in_schema=False)
def web_manifest():
    target = _resolve_static_file("manifest.webmanifest")
    if not target:
        raise HTTPException(404, "Web manifest not found")
    return FileResponse(
        target,
        media_type="application/manifest+json; charset=utf-8",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/icons/{filename:path}", include_in_schema=False)
def pwa_icon(filename: str):
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(404, "Icon not found")
    target = _resolve_static_file("icons", filename)
    if not target:
        raise HTTPException(404, "Icon not found")
    media = "image/png" if target.suffix == ".png" else "image/svg+xml" if target.suffix == ".svg" else None
    return FileResponse(target, media_type=media, headers={"Cache-Control": "public, max-age=86400"})


if dist.exists():
    app.mount("/",StaticFiles(directory=dist,html=True),name="desktop")
