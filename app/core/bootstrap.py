from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import Base, engine
from app.core.security import hash_password
from app.models.entities import AlertSource, UserAccount
from app.services.knowledge import KnowledgeService


def create_schema() -> None:
    Base.metadata.create_all(bind=engine)
    _add_missing_columns()


def _add_missing_columns() -> None:
    """create_all 不会给已存在的表加列；这里补齐后续版本新增的列（MySQL / SQLite 通用）。"""
    from sqlalchemy import inspect, text
    additions = {"knowledge_chunks": {"tenant_id": "VARCHAR(64) NOT NULL DEFAULT '*'"},
                 "user_accounts": {"attributes_json": "TEXT"}}
    inspector = inspect(engine)
    with engine.begin() as conn:
        for table, columns in additions.items():
            if not inspector.has_table(table):
                continue
            existing = {c["name"] for c in inspector.get_columns(table)}
            for name, ddl in columns.items():
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


DEFAULT_ATTRIBUTES = {
    "admin": {"tenants": ["*"], "environments": ["*"], "services": ["*"]},
    "viewer": {"tenants": ["default"], "environments": ["production"], "services": []},
}


def _seed_attributes(db: Session) -> None:
    """已有库里的内置账号补上 ABAC 属性；其他账号没有属性时保持“无任何授权”。"""
    import json
    for user in db.query(UserAccount).filter(UserAccount.username.in_(DEFAULT_ATTRIBUTES)).all():
        if not user.attributes_json:
            user.attributes_json = json.dumps(DEFAULT_ATTRIBUTES[user.username])
    db.commit()


def seed_data(db: Session) -> None:
    _seed_data(db)
    _seed_attributes(db)


def _seed_data(db: Session) -> None:
    if db.query(UserAccount).count() == 0:
        admin = UserAccount(username="admin", display_name="告警管理员", password_hash=hash_password("admin123"))
        admin.roles = {"ROLE_ADMIN"}
        viewer = UserAccount(username="viewer", display_name="值班观察员", password_hash=hash_password("viewer123"))
        viewer.roles = {"ROLE_ADMIN"}
        db.add_all([admin, viewer])
        db.commit()
    for name, kind, desc in [("webhook", "webhook", "通用 Webhook 告警"), ("prometheus", "prometheus", "Prometheus Alertmanager 告警")]:
        if db.query(AlertSource).filter(AlertSource.name == name).first() is None:
            db.add(AlertSource(name=name, kind=kind, description=desc))
    db.commit()
    service = KnowledgeService(db, get_settings())
    root = Path(__file__).resolve().parents[1]
    for file in sorted((root / "knowledge").glob("*.md")):
        service.ensure_source(file.name, file.read_text(encoding="utf-8"))
