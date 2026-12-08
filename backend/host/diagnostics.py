"""Own the registered Doctor rules and their single service instance."""
from threading import Lock

from backend.application.diagnostics import Diagnostics
from backend.diagnostics import doctor as doctor_checks
from backend.host.server import current_owned_uvicorn_server
from doctor_service import DoctorRule, DoctorService


_APP_DOCTOR_SERVICE: DoctorService | None = None
_APP_DOCTOR_SERVICE_LOCK = Lock()


def listener_address() -> tuple[str, int]:
    config = getattr(current_owned_uvicorn_server(), "config", None)
    host = str(getattr(config, "host", "127.0.0.1") or "127.0.0.1")
    port = int(getattr(config, "port", 8757) or 8757)
    return host, port


def app_doctor_service(diagnostics: Diagnostics) -> DoctorService:
    global _APP_DOCTOR_SERVICE
    with _APP_DOCTOR_SERVICE_LOCK:
        if _APP_DOCTOR_SERVICE is not None:
            return _APP_DOCTOR_SERVICE
        service = DoctorService(diagnostics.build_doctor_service_context)
        service.register_rule(DoctorRule("app.runtime_settings", "Runtime", "Runtime settings", doctor_checks._detect_runtime_settings_doctor))
        service.register_rule(DoctorRule("checkpoint.backend", "Rollback", "Checkpoint backend", diagnostics._detect_checkpoint_doctor, diagnostics._repair_checkpoint_doctor))
        service.register_rule(DoctorRule("skills.registry", "Skills", "Skill registry", diagnostics._detect_skills_doctor, diagnostics._repair_skills_doctor))
        service.register_rule(DoctorRule("session.storage", "Session storage", "Session store integrity", diagnostics._detect_session_storage_doctor, diagnostics._repair_session_storage_doctor))
        service.register_rule(DoctorRule("unity.mcp.package", "Unity environment", "VRCForge MCP Core", doctor_checks._doctor_component_detect("mcpPackageConfigured")))
        service.register_rule(DoctorRule("unity.mcp.bridge", "Unity environment", "Unity MCP bridge", doctor_checks._doctor_component_detect("unityMcpBridgeReachable"), diagnostics._repair_unity_bridge_doctor))
        service.register_rule(DoctorRule("unity.mcp.instance", "Unity environment", "Unity instance registration", doctor_checks._doctor_component_detect("unityMcpInstance"), diagnostics._repair_unity_bridge_doctor))
        service.register_rule(DoctorRule("security.developer_options", "Security", "Developer Options posture", doctor_checks._detect_security_developer_options))
        service.register_rule(DoctorRule("security.gateway_token_age", "Security", "Gateway token age", doctor_checks._detect_security_token_age))
        service.register_rule(DoctorRule("security.trusted_signers", "Security", "Trusted Skill signers", doctor_checks._detect_security_trusted_signers))
        _APP_DOCTOR_SERVICE = service
        return service
