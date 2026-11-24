from typing import Annotated, Any

import json
import logging

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import current_user, require_admin
from app.models.entities import UserAccount
from app.schemas.dtos import AckRequest, AlertIngestResponse, AlertWebhookRequest, ChatRequest, IncidentNoteRequest, KnowledgeIngestRequest, KnowledgeIngestResponse, ResolveRequest, authority
from app.services.alerting import AlertIngestService, IncidentService
from app.services.chat import ChatService
from app.services.knowledge import KnowledgeService
from app.services.report import ReportService
from app.services.skills import AlertSkillLibrary

router = APIRouter()


@router.get("/actuator/health")
def health():
    return {"status": "UP", "service": "EvoHarnessAlert"}


@router.get("/api/profile")
def profile(user: Annotated[UserAccount, Depends(current_user)]):
    return {"id": user.id, "username": user.username, "displayName": user.display_name, "roles": [authority(role) for role in user.roles]}


logger = logging.getLogger(__name__)


def _submit_orchestration(http: Request, result) -> str | None:
    """告警落库后交给新编排层；失败只记日志，不能影响告警接收。只处理 firing 状态的告警。"""
    service = getattr(http.app.state, "orchestration", None)
    if service is None or str(result.alert.status).upper() != "FIRING":  # 旧接入层把状态归一化为大写
        return None
    from app.orchestration.service import snapshot_from_event
    alert = result.alert
    try:
        snapshot = snapshot_from_event(
            event_id=alert.id, incident_id=result.incident.id if result.incident else None, title=alert.title,
            labels=json.loads(alert.labels_json or "{}"), annotations=json.loads(alert.annotations_json or "{}"),
            severity=alert.severity, alert_type=alert.alert_type, starts_at=alert.starts_at,
            default_tenant=get_settings().orchestration_default_tenant)
        return service.submit(snapshot)
    except Exception as exc:
        logger.warning("告警提交编排层失败 alert=%s error_type=%s", alert.id, type(exc).__name__)
        return None


def _response(result, orchestration_id: str | None) -> AlertIngestResponse:
    return AlertIngestResponse(alertId=result.alert.id, incidentId=result.incident.id if result.incident else None, severity=result.alert.severity, alertType=result.alert.alert_type, status=result.alert.status, fingerprint=result.alert.fingerprint, queuedJobs=result.queued_jobs, orchestrationIncidentId=orchestration_id, message="告警已接收")


@router.post("/api/alerts/webhook")
async def ingest_webhook(request: AlertWebhookRequest, http: Request, db: Annotated[Session, Depends(get_db)]):
    result = AlertIngestService(db, get_settings()).ingest_webhook(request)
    return _response(result, _submit_orchestration(http, result))


@router.post("/api/alerts/prometheus")
async def ingest_prometheus(payload: dict[str, Any], http: Request, db: Annotated[Session, Depends(get_db)]):
    try:
        results = AlertIngestService(db, get_settings()).ingest_prometheus(payload)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"message": f"已接收 {len(results)} 条 Prometheus 告警",
            "items": [_response(item, _submit_orchestration(http, item)).model_dump() for item in results]}


def _authorized_incident(http: Request, incident_id: str, user: UserAccount, action):
    """取 Incident 并做 RBAC + ABAC 判定；无权访问与不存在返回同样的 404，不泄露其他租户的 Incident 是否存在。"""
    from app.core.access import Resource, authorize, subject_from_user
    service = getattr(http.app.state, "orchestration", None)
    if service is None:
        raise HTTPException(404, "新编排层未开启（ORCHESTRATION_ENABLED=false）")
    try:
        incident = service.store.get_incident(incident_id)
    except KeyError:
        raise HTTPException(404, "Incident 不存在") from None
    alert = incident.alert
    decision = authorize(subject_from_user(user), action,
                         Resource(incident.tenant_id, alert.environment, alert.service_id))
    if not decision.allowed:
        logger.info("拒绝访问 user=%s action=%s reason=%s", user.username, action.value, decision.reason)
        raise HTTPException(404, "Incident 不存在")
    return service, incident


@router.get("/api/admin/orchestration/incidents/{incident_id}")
def orchestration_incident(incident_id: str, http: Request, user: Annotated[UserAccount, Depends(current_user)]):
    from app.core.access import Action
    service, _ = _authorized_incident(http, incident_id, user, Action.VIEW_INCIDENT)
    return service.describe(incident_id)


@router.post("/api/admin/orchestration/incidents/{incident_id}/approvals/{action_id}")
def orchestration_approve(incident_id: str, action_id: str, body: dict[str, Any], http: Request,
                          user: Annotated[UserAccount, Depends(current_user)]):
    """人工审批处置动作：先过 RBAC + ABAC，再由编排层按风险等级（APPROVER_ROLES）、租户、服务范围二次校验。"""
    from app.core.access import Action, subject_from_user
    from app.orchestration.remediation_flow import ApprovalError, Approver
    service, incident = _authorized_incident(http, incident_id, user, Action.APPROVE_ACTION)
    subject = subject_from_user(user)
    approver = Approver(principal_id=user.username, principal_type="user", tenant_id=incident.tenant_id,
                        roles=subject.approval_roles, service_scope=subject.services - {"*"})
    try:
        record = service.orchestrator.submit_approval(incident_id, action_id, approver,
                                                      approve=bool(body.get("approve")), comment=str(body.get("comment", ""))[:500])
    except ApprovalError as exc:
        raise HTTPException(403, str(exc)) from None
    return {"approvalId": record.approval_id, "approved": bool(body.get("approve"))}


@router.get("/api/agent/status")
def agent_status(user: Annotated[UserAccount, Depends(current_user)]):
    settings = get_settings()
    provider = settings.ai_provider.lower()
    model = settings.ollama_model if provider == "ollama" else settings.openai_model if provider == "openai" else "mock"
    return {
        "provider": provider,
        "model": model,
        "realModelEnabled": provider in {"ollama", "openai"},
        "agentFramework": {"requested": settings.agent_framework, "active": "event_driven_multi_agent", "available": ["event_driven_multi_agent"], "fallback": False},
        "agents": [
            {"name": "CoordinatorAgent", "status": "READY", "description": "确定性归一、任务板调度与最终采纳"},
            {"name": "ContextAgent", "status": "READY", "description": "检索 runbook、知识库和会话记忆"},
            {"name": "ResponseAgent", "status": "READY", "description": "生成摘要、影响判断和处置建议"},
            {"name": "SafetyAgent", "status": "READY", "description": "审查候选回复的安全性与止血建议"},
        ],
        "skills": AlertSkillLibrary.status_items(),
        "loop": {
            "type": "event-driven-multi-agent",
            "maxSteps": settings.agent_runtime_max_steps,
            "maxClaimsPerRound": settings.agent_runtime_max_claims_per_round,
            "maxClaimsPerAgent": settings.agent_runtime_max_claims_per_agent,
            "finalAcceptMinConfidence": settings.agent_final_accept_min_confidence,
            "scheduler": "claim-based-actor-runtime",
        },
    }


@router.post("/api/chat/stream")
def chat_stream(request: ChatRequest, user: Annotated[UserAccount, Depends(current_user)], db: Annotated[Session, Depends(get_db)]):
    """对话式排障（SSE 流式）：值班人员贴告警原文或追问根因。"""
    service = ChatService(db, get_settings())
    return StreamingResponse(service.stream_chat(user, request), media_type="text/event-stream")


@router.get("/api/admin/alerts")
def admin_alerts(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).alerts()


@router.get("/api/admin/incidents")
def admin_incidents(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).incidents()


@router.post("/api/admin/incidents/{incident_id}/ack")
def ack_incident(incident_id: int, request: AckRequest, _: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    try:
        return ReportService(db)._incident(IncidentService(db).acknowledge(incident_id, request.actor, request.note))
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/admin/incidents/{incident_id}/resolve")
def resolve_incident(incident_id: int, request: ResolveRequest, _: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    try:
        return ReportService(db)._incident(IncidentService(db).resolve(incident_id, request.actor, request.note))
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/admin/incidents/{incident_id}/notes")
def add_incident_note(incident_id: int, request: IncidentNoteRequest, _: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    try:
        row = IncidentService(db).add_note(incident_id, request.actor, request.note)
        return {"id": row.id, "incidentId": row.incident_id, "actor": row.actor, "note": row.note, "createdAt": row.created_at}
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/api/admin/incidents/{incident_id}/notes")
def incident_notes(incident_id: int, _: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).incident_notes(incident_id)


@router.get("/api/admin/ledger-records")
def admin_ledger(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).ledger_records()


@router.get("/api/admin/notifications")
def admin_notifications(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).notification_records()


@router.get("/api/admin/tool-jobs")
def admin_tool_jobs(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).tool_jobs()


@router.get("/api/admin/dead-letters")
def admin_dead_letters(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).dead_letters()


@router.get("/api/admin/agent-traces")
def admin_agent_traces(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).agent_run_traces()


@router.get("/api/admin/tool-audits")
def admin_tool_audits(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return ReportService(db).tool_audits()


@router.post("/api/admin/knowledge")
def ingest_knowledge(request: KnowledgeIngestRequest, user: Annotated[UserAccount, Depends(current_user)], db: Annotated[Session, Depends(get_db)]):
    from app.core.access import Action, Resource, authorize, subject_from_user
    subject = subject_from_user(user)
    if request.tenantId == "*" and not subject.is_admin:
        raise HTTPException(403, "只有平台管理员能写入全局共享文档")
    decision = authorize(subject, Action.MANAGE_KNOWLEDGE, Resource(request.tenantId))
    if not decision.allowed:
        raise HTTPException(403, decision.reason)
    chunks = KnowledgeService(db, get_settings()).ingest(request.source, request.content, request.tenantId)
    return KnowledgeIngestResponse(source=request.source, chunks=chunks)


@router.get("/api/admin/knowledge/status")
def knowledge_status(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)]):
    return KnowledgeService(db, get_settings()).status()


@router.post("/api/admin/knowledge/file")
async def ingest_file(_: Annotated[UserAccount, Depends(require_admin)], db: Annotated[Session, Depends(get_db)], file: UploadFile = File(...)):
    chunks = KnowledgeService(db, get_settings()).ingest_file(file.filename or "uploaded-file", await file.read())
    return KnowledgeIngestResponse(source=file.filename or "uploaded-file", chunks=chunks)
