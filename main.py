from __future__ import annotations

import os
import uuid
import datetime as dt
import socket
from typing import Optional, Literal, List, Set, Tuple

import requests
from fastapi import FastAPI, HTTPException, Query, Depends, Response
from pydantic import BaseModel, Field
from fnmatch import fnmatch

from sqlalchemy import (
    create_engine, String, Integer, DateTime, UniqueConstraint,
    select, func, delete, Boolean
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, Session, sessionmaker

# =========================
# 共通設定
# =========================
M365_BASE = "https://endpoints.office.com"
DB_URL = os.environ.get("DB_URL", "sqlite:///./m365_endpoints.db")
DEFAULT_INSTANCE = os.environ.get("M365_INSTANCE", "Worldwide")
CLIENT_REQUEST_ID = os.environ.get("CLIENT_REQUEST_ID", str(uuid.uuid4()))

# =========================
# データベース関連
# =========================
class Base(DeclarativeBase):
    pass

class VersionInfo(Base):
    __tablename__ = "versions"
    instance: Mapped[str] = mapped_column(String(32), primary_key=True)
    latest: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    last_checked: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)

class Record(Base):
    """
    正規化済みの最小スキーマ：
      - endpoint_set_id: Microsoftエンドポイントセットの "id"
      - type: fqdn / ipv4 / ipv6
      - value: FQDN文字列 or プレフィックス
      - source_version: Microsoftの配布バージョン（YYYYMMDDNN）
    """
    __tablename__ = "records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    instance: Mapped[str] = mapped_column(String(32), index=True)
    # FQDNとIPv4/IPv6アドレスをidベースでマッピングする
    endpoint_set_id: Mapped[int] = mapped_column(Integer, index=True)
    type: Mapped[str] = mapped_column(String(8), index=True)
    value: Mapped[str] = mapped_column(String(255), index=True)

    source_version: Mapped[str] = mapped_column(String(16), index=True)
    first_seen: Mapped[dt.datetime] = mapped_column(DateTime, default=dt.datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("instance", "source_version", "endpoint_set_id", "type", "value", name="uq_rec"),
    )

class EndpointSetMeta(Base):
    """
    エンドポイントセット（id）単位のメタ情報を保持
    """
    __tablename__ = "endpoint_set_meta"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance: Mapped[str] = mapped_column(String(32), index=True)
    source_version: Mapped[str] = mapped_column(String(16), index=True)
    endpoint_set_id: Mapped[int] = mapped_column(Integer, index=True)

    service_area: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    service_area_display_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    tcp_ports: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    udp_ports: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    express_route: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    category: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    required: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)

    __table_args__ = (
        UniqueConstraint("instance", "source_version", "endpoint_set_id", name="uq_meta_key"),
    )

engine = create_engine(DB_URL, future=True)
Base.metadata.create_all(engine)
SessionLocal = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)

def get_db():
    with SessionLocal() as s:
        yield s

# =========================
# Microsoft Web Service
# =========================
def ms_get_version(instance: str) -> str:
    r = requests.get(
        f"{M365_BASE}/version/{instance}",
        params={"ClientRequestId": CLIENT_REQUEST_ID},
        timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    latest = data.get("latest") if isinstance(data, dict) else None
    if not latest:
        raise RuntimeError(f"Unexpected /version response: {data}")
    return latest

def ms_get_endpoints(instance: str) -> list[dict]:
    r = requests.get(
        f"{M365_BASE}/endpoints/{instance}",
        params={"ClientRequestId": CLIENT_REQUEST_ID},
        timeout=60,
    )
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, list):
        raise RuntimeError(f"Unexpected /endpoints response: {type(data)}")
    return data

# =========================
# 正規化
# =========================
def normalize_fqdn_ip(instance: str, version: str, eps: list[dict]) -> Tuple[List[Record], List[EndpointSetMeta]]:
    recs: list[Record] = []
    metas: list[EndpointSetMeta] = []
    now = dt.datetime.utcnow()
    for e in eps:
        set_id = e.get("id")

        # メタ情報
        metas.append(EndpointSetMeta(
            instance=instance,
            source_version=version,
            endpoint_set_id=set_id,
            service_area=e.get("serviceArea"),
            service_area_display_name=e.get("serviceAreaDisplayName"),
            tcp_ports=e.get("tcpPorts"),
            udp_ports=e.get("udpPorts"),
            express_route=e.get("expressRoute"),
            category=e.get("category"),
            required=e.get("required"),
        ))

        # FQDN
        for fqdn in e.get("urls", []) or []:
            recs.append(Record(instance=instance, endpoint_set_id=set_id,
                               type="fqdn", value=fqdn,
                               source_version=version, first_seen=now))
        # IP
        for ip in e.get("ips", []) or []:
            kind = "ipv6" if ":" in ip else "ipv4"
            recs.append(Record(instance=instance, endpoint_set_id=set_id,
                               type=kind, value=ip,
                               source_version=version, first_seen=now))
    return recs, metas

# =========================
# FastAPI
# =========================
app = FastAPI(
    title="M365 FQDN/IP DB (FastAPI)",
    version="1.1.0",
    description="Microsoft endpoints.office.com から FQDN と IP プレフィックスを取り込み、JSON/EDLで返す。serviceAreaDisplayName での参照APIを追加。",
)

# ---- Schemas ----
class RefreshOut(BaseModel):
    instance: str
    previous_version: Optional[str]
    latest_remote: str
    updated: bool
    counts: dict

class ListOut(BaseModel):
    instance: str
    version: str
    type: Literal["fqdn","ipv4","ipv6"]
    items: List[str]

class ServiceListOut(BaseModel):
    instance: str
    version: str
    services: List[str] = Field(description="serviceAreaDisplayName の昇順ユニーク一覧")

class ServiceEndpointsOut(BaseModel):
    instance: str
    version: str
    service: str
    endpoint_set_ids: List[int]
    fqdns: List[str]
    ipv4_prefixes: List[str]
    ipv6_prefixes: List[str]

@app.get("/health")
def health():
    return {"ok": True, "time": dt.datetime.utcnow().isoformat()}

# 1) 情報取得
@app.post("/refresh", response_model=RefreshOut)
def refresh(instance: str = Query(DEFAULT_INSTANCE), db: Session = Depends(get_db)):
    latest_remote = ms_get_version(instance)
    vi = db.get(VersionInfo, instance)
    previous = vi.latest if vi and vi.latest else None

    if previous == latest_remote:
        return RefreshOut(instance=instance, previous_version=previous,
                          latest_remote=latest_remote, updated=False,
                          counts={"inserted": 0})

    eps = ms_get_endpoints(instance)
    rows, metas = normalize_fqdn_ip(instance, latest_remote, eps)

    # 同バージョンの既存を削除してから入れ直す（records と meta）
    db.execute(delete(Record).where(
        Record.instance == instance, Record.source_version == latest_remote
    ))
    db.execute(delete(EndpointSetMeta).where(
        EndpointSetMeta.instance == instance, EndpointSetMeta.source_version == latest_remote
    ))
    db.commit()

    inserted = 0
    # メタ → レコードの順で挿入
    for m in metas:
        try:
            db.add(m)
            db.flush()
            db.commit()
        except Exception:
            db.rollback()

    for r in rows:
        try:
            db.add(r)
            db.flush()
            inserted += 1
            db.commit()
        except Exception:
            db.rollback()

    # バージョンメタ更新
    if not vi:
        vi = VersionInfo(instance=instance, latest=latest_remote, last_checked=dt.datetime.utcnow())
        db.add(vi)
    else:
        vi.latest = latest_remote
        vi.last_checked = dt.datetime.utcnow()
    db.commit()

    return RefreshOut(instance=instance, previous_version=previous,
                      latest_remote=latest_remote, updated=True,
                      counts={"inserted": inserted, "endpoint_sets": len(eps)})

# 2) 一覧（JSON）
@app.get("/endpoints", response_model=ListOut)
def list_endpoints(
    instance: str = Query(DEFAULT_INSTANCE),
    type: Literal["fqdn","ipv4","ipv6"] = Query(...),
    version: Optional[str] = None,
    limit: int = Query(5000, ge=1, le=20000),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    # バージョン未指定なら最新
    if not version:
        version = db.execute(
            select(func.max(Record.source_version)).where(Record.instance == instance)
        ).scalar_one_or_none()
        if not version:
            raise HTTPException(status_code=404, detail="No data. Run /refresh first.")

    stmt = select(Record.value).where(
        Record.instance == instance,
        Record.source_version == version,
        Record.type == type
    ).order_by(Record.value).offset(offset).limit(limit)

    items = [row[0] for row in db.execute(stmt).all()]
    # 重複排除しつつ順序維持
    items = list(dict.fromkeys(items))

    return ListOut(instance=instance, version=version, type=type, items=items)

# 3) EDL（text/plain）
@app.get("/edl/fqdn")
def edl_fqdn(instance: str = Query(DEFAULT_INSTANCE), version: Optional[str] = None, db: Session = Depends(get_db)):
    if not version:
        version = db.execute(
            select(func.max(Record.source_version)).where(Record.instance == instance)
        ).scalar_one_or_none()
        if not version:
            raise HTTPException(status_code=404, detail="No data. Run /refresh first.")
    stmt = select(Record.value).where(
        Record.instance == instance, Record.source_version == version, Record.type == "fqdn"
    ).order_by(Record.value)
    body = "\n".join(v for (v,) in db.execute(stmt).all())
    return Response(content=body, media_type="text/plain")

@app.get("/edl/ipv4")
def edl_ipv4(instance: str = Query(DEFAULT_INSTANCE), version: Optional[str] = None, db: Session = Depends(get_db)):
    if not version:
        version = db.execute(
            select(func.max(Record.source_version)).where(Record.instance == instance)
        ).scalar_one_or_none()
        if not version:
            raise HTTPException(status_code=404, detail="No data. Run /refresh first.")
    stmt = select(Record.value).where(
        Record.instance == instance, Record.source_version == version, Record.type == "ipv4"
    ).order_by(Record.value)
    body = "\n".join(v for (v,) in db.execute(stmt).all())
    return Response(content=body, media_type="text/plain")

# 4) FQDNからIPプレフィックス取得
@app.get("/endpoints/map")
def map_fqdn_to_prefix(
    fqdn: str,
    instance: str = Query(DEFAULT_INSTANCE),
    version: Optional[str] = None,
    db: Session = Depends(get_db)
):
    # 1) 対象バージョン
    if not version:
        version = db.execute(
            select(func.max(Record.source_version)).where(Record.instance == instance)
        ).scalar_one_or_none()
        if not version:
            raise HTTPException(status_code=404, detail="No data. Run /refresh first.")

    # 2) FQDN（ワイルドカード可）に一致する endpoint_set_id を抽出
    rows = db.execute(
        select(Record.endpoint_set_id, Record.value).where(
            Record.instance == instance,
            Record.source_version == version,
            Record.type == "fqdn"
        )
    ).all()
    matched_set_ids: Set[int] = {sid for (sid, url) in rows if fnmatch(url, fqdn)}
    matched_fqdns = sorted({url for (sid, url) in rows if fnmatch(url, fqdn)})

    if not matched_set_ids:
        return {
            "fqdn_query": fqdn,
            "instance": instance,
            "version": version,
            "matched_fqdns": [],
            "ipv4_prefixes": [],
            "ipv6_prefixes": []
        }

    # 3) 同じセットIDに属する IP を収集
    ip_rows = db.execute(
        select(Record.type, Record.value).where(
            Record.instance == instance,
            Record.source_version == version,
            Record.endpoint_set_id.in_(matched_set_ids),
            Record.type.in_(("ipv4","ipv6"))
        )
    ).all()
    ipv4 = sorted({v for (t, v) in ip_rows if t == "ipv4"})
    ipv6 = sorted({v for (t, v) in ip_rows if t == "ipv6"})

    return {
        "fqdn_query": fqdn,
        "instance": instance,
        "version": version,
        "matched_fqdns": matched_fqdns,
        "ipv4_prefixes": ipv4,
        "ipv6_prefixes": ipv6
    }

# 5) ライブDNS解決
@app.get("/dns/resolve")
def dns_resolve(fqdn: str):
    addrs: Set[str] = set()
    try:
        for fam, socktype, proto, canonname, sockaddr in socket.getaddrinfo(fqdn, None, 0, 0, 0, 0):
            ip = sockaddr[0]
            addrs.add(ip)
    except socket.gaierror as e:
        raise HTTPException(status_code=404, detail=f"DNS resolve failed: {e}")
    v4 = sorted(a for a in addrs if ":" not in a)
    v6 = sorted(a for a in addrs if ":" in a)
    return {"fqdn": fqdn, "ipv4": v4, "ipv6": v6}

# 6) 追加：serviceAreaDisplayName の一覧
@app.get("/services", response_model=ServiceListOut)
def list_services(
    instance: str = Query(DEFAULT_INSTANCE),
    version: Optional[str] = None,
    db: Session = Depends(get_db),
):
    # 対象バージョン
    if not version:
        version = db.execute(
            select(func.max(EndpointSetMeta.source_version)).where(EndpointSetMeta.instance == instance)
        ).scalar_one_or_none()
        if not version:
            raise HTTPException(status_code=404, detail="No data. Run /refresh first.")

    # 一意な display name 一覧
    q = select(EndpointSetMeta.service_area_display_name).where(
        EndpointSetMeta.instance == instance,
        EndpointSetMeta.source_version == version,
        EndpointSetMeta.service_area_display_name.is_not(None)
    ).order_by(EndpointSetMeta.service_area_display_name)

    services = [row[0] for row in db.execute(q).all()]
    services = list(dict.fromkeys(services))  # 念のため重複排除
    return ServiceListOut(instance=instance, version=version, services=services)

# 7) 追加：指定サービスの URL / IP を返す
@app.get("/services/{service}/endpoints", response_model=ServiceEndpointsOut)
def get_service_endpoints(
    service: str,
    instance: str = Query(DEFAULT_INSTANCE),
    version: Optional[str] = None,
    type: Literal["all","fqdn","ipv4","ipv6"] = Query("all"),
    db: Session = Depends(get_db),
):
    # 対象バージョン
    if not version:
        version = db.execute(
            select(func.max(EndpointSetMeta.source_version)).where(EndpointSetMeta.instance == instance)
        ).scalar_one_or_none()
        if not version:
            raise HTTPException(status_code=404, detail="No data. Run /refresh first.")

    # サービスに一致する endpoint_set_id を取得（完全一致）
    meta_rows = db.execute(
        select(EndpointSetMeta.endpoint_set_id).where(
            EndpointSetMeta.instance == instance,
            EndpointSetMeta.source_version == version,
            EndpointSetMeta.service_area_display_name == service
        )
    ).all()
    set_ids = sorted({sid for (sid,) in meta_rows})
    if not set_ids:
        raise HTTPException(status_code=404, detail=f"Service not found: {service}")

    # 取得タイプ
    if type == "all":
        types_to_fetch: Tuple[str, ...] = ("fqdn", "ipv4", "ipv6")
    else:
        types_to_fetch = (type,)

    rows = db.execute(
        select(Record.type, Record.value).where(
            Record.instance == instance,
            Record.source_version == version,
            Record.endpoint_set_id.in_(set_ids),
            Record.type.in_(types_to_fetch)
        )
    ).all()

    fqdns = sorted({v for (t, v) in rows if t == "fqdn"})
    ipv4s = sorted({v for (t, v) in rows if t == "ipv4"})
    ipv6s = sorted({v for (t, v) in rows if t == "ipv6"})

    return ServiceEndpointsOut(
        instance=instance,
        version=version,
        service=service,
        endpoint_set_ids=set_ids,
        fqdns=fqdns if ("fqdn" in types_to_fetch or type == "all") else [],
        ipv4_prefixes=ipv4s if ("ipv4" in types_to_fetch or type == "all") else [],
        ipv6_prefixes=ipv6s if ("ipv6" in types_to_fetch or type == "all") else [],
    )

# =========================
# main
# =========================
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app",
                host=os.environ.get("HOST", "0.0.0.0"),
                port=int(os.environ.get("PORT", "8000")),
                reload=True)
