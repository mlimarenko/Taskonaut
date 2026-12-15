"""Product actions that authorize the individual account rather than a native user."""

from __future__ import annotations

from fastapi import HTTPException, Request

from .product_identity import ProductIdentityAdapter, ProductPrincipal

PRODUCT_ACTIONS: dict[str, tuple[str, str]] = {
    "listProductAutomations": ("list_automations", "List automations and their migration state."),
    "getProductAutomationPreview": ("get_automation_preview", "Read an automation preview: definition, blockers, schedule and capabilities."),
    "listProductAutomationHistory": ("list_automation_history", "Read an automation's admission history."),
    "createProductAutomation": ("create_automation", "Create a paused automation from a graph revision and triggers."),
    "previewProductAutomationLaunchFields": ("preview_automation_launch_fields", "Preview the launch fields shared by an automation's triggers."),
    "updateProductAutomation": ("update_automation", "Revise an automation's definition and request re-migration."),
    "migrateProductAutomation": ("migrate_automation", "Bind an automation to the native harness and capture its authority."),
    "runProductAutomation": ("run_automation", "Run an owner's migrated automation once now."),
    "setProductAutomationState": ("set_automation_state", "Enable, pause or retire an automation."),
    "listProductSkills": ("list_skill_library", "List canonical skills the account can read and manage."),
    "getCreatedProductSkill": ("get_created_skill", "Look up a skill by the original creation request key."),
    "getProductSkill": ("get_skill", "Read a skill's detail, files and capabilities."),
    "createProductSkill": ("create_skill", "Create a personal or organization skill."),
    "updateProductSkill": ("update_skill", "Revise a skill's content and supporting files."),
    "setProductSkillArchive": ("set_skill_archive", "Archive or restore a skill."),
}


async def mcp_product_principal(
    request: Request, identity: ProductIdentityAdapter, *, mutation: bool = False,
) -> ProductPrincipal:
    reader = getattr(request.state, "mcp_reader", None)
    if reader is None:
        return await identity.authenticate(request, mutation=mutation)
    if reader.principal is None or not reader.principal.individual or reader.principal.id != reader.user.id:
        raise HTTPException(401, "An individual product account is required.")
    return reader.principal
