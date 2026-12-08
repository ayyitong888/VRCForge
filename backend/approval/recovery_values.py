"""Shared recovery values used by the approval transaction and recovery services."""

APPLY_RECOVERY_SCHEMA = "vrcforge.interrupted_apply_recovery.v1"
APPLY_RECOVERY_ACTIVE_STATUSES = {"applying", "pending", "unknown", "needs_recovery", "restore_failed", "rollback_failed"}
APPLY_RECOVERY_EXEMPT_WRITE_TARGETS = {"vrcforge_restore_checkpoint", "vrcforge_resolve_interrupted_apply_recovery"}
ROLLBACK_FRAMEWORK_PACKAGES = {
    "modular_avatar": {"label": "Modular Avatar", "packageIds": ["nadena.dev.modular-avatar"]},
    "vrcfury": {"label": "VRCFury", "packageIds": ["com.vrcfury.vrcfury"]},
    "ndmf": {"label": "NDMF", "packageIds": ["nadena.dev.ndmf"]},
}
UNITY_RESTORE_GENERATED_CACHE_DIRS = ("Bee", "ScriptAssemblies")
UNITY_RESTORE_PRESERVED_CACHE_DIRS = ("PackageCache",)
ROLLBACK_POLICY_SCHEMA = "vrcforge.write_rollback_policy.v1"
