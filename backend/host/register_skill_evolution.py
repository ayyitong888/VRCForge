from __future__ import annotations


def register_skill_evolution_writes(*, register_write_handler, skill_packages) -> None:
    register_write_handler(
        "vrcforge_save_personal_skill_fusion",
        "When to use: save and export a personal Skill to the requested unused .vsk path when the user asks to save a specified fusion or adopts a proposed one for saving. Read all three texts first. Use the user's exact skillId. The host adds the personal. prefix to the package ID only. For a completed real task, captureMode=task may save its complete learned instructions using verified source versions without claiming a three-way comparison. Preserve selected user edits and newer official improvements, and retain derivedFrom lineage. When NOT to use: do not save a fusion from version metadata alone, when any fusion source body is missing, for comparison or advice alone, or over an existing Skill/package path. Negative example: discussing a possible export path does not request an export.",
        "medium",
        skill_packages.save_personal_fusion_sync,
    )
    register_write_handler(
        "vrcforge_rollback_personal_skill_version",
        "When to use: after the user explicitly approves restoring an exact earlier, verified version of the same installed personal Skill lineage, export that archived version to the requested new .vsk path and restore it through the existing package transaction. When NOT to use: do not target an official or unrelated Skill, skip confirmation, use an unverified or missing archive version, or overwrite an existing output. Negative example: never use ordinary package import or a user-provided version string as proof that a rollback archive exists.",
        "medium",
        skill_packages.rollback_personal_skill_version_sync,
    )
