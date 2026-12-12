from __future__ import annotations

from typing import Any, Callable

from backend.common.values import ensure_dict, summarize_text
from backend.providers.configuration_service import ProviderConfigurationService
from chat_attachment_limits import MAX_MESSAGE_FILE_ATTACHMENTS
from provider_vision_service import VisionModelConfig, VisionProfileConfig


RUNTIME_VISION_ANALYSIS_MAX_CHARS = 4_000


def main_config(configuration: ProviderConfigurationService) -> VisionModelConfig:
    config = configuration.current_api_config()
    return VisionModelConfig(
        provider=config.provider,
        api_key=config.api_key,
        base_url=config.base_url,
        model=config.model,
        api_type=config.api_type, gateway=config.gateway,
    )


def profile_config(configuration: ProviderConfigurationService) -> VisionProfileConfig:
    config = configuration.current_vision_config()
    return VisionProfileConfig(
        provider=config.provider,
        api_key=config.api_key,
        base_url=config.base_url,
        model=config.model,
        enabled=config.enabled,
        api_type=config.api_type, gateway=config.gateway,
    )


def run_vision_analysis(
    hook: Callable[[str, list[dict[str, Any]]], Any] | None,
    message: str,
    image_attachments: list[dict[str, Any]],
) -> dict[str, Any]:
    """Delegate image attachments to the host-configured vision model.

    - hook 返回 analyzed → 结果作为带标签的 vision run step 注入本轮；
    - hook 返回 unconfigured / hook 缺失 → 诚实提示；
    - hook 返回 error → 保留 provider/model/source 和重试处置；明确拒图
      会丢弃原始图片字节，只有瞬时 Provider 失败才保留供有界重试；
    - hook 抛错 → 未分类 error 状态 + 有界错误信息，图片不保留。
    视觉调用的 token 用量只记录在返回的 payload/step 上，绝不写入
    文本规划器的聊天上下文用量。
    """
    names = [
        summarize_text(str(item.get("name") or "image"), 120)
        for item in image_attachments[:MAX_MESSAGE_FILE_ATTACHMENTS]
    ]
    base: dict[str, Any] = {
        "schema": "vrcforge.vision_analysis.v1",
        "imageCount": len(image_attachments),
        "imageNames": names,
    }
    if hook is None:
        return {
            **base,
            "status": "unconfigured",
            "reason": "vision_hook_missing",
            "notice": (
                "（当前主模型无法识图：本轮附带的图片没有被读取。"
                "可在 设置 > 模型与 Provider 里配置一个视觉模型，之后图片会自动交给它分析。）"
            ),
        }
    try:
        raw = hook(message, image_attachments)
    except Exception as exc:  # noqa: BLE001 - 视觉委托失败必须诚实上报，不静默。
        return {
            **base,
            "status": "error",
            "error": summarize_text(str(exc), 500),
            "errorType": "provider_failure",
            "retryable": False,
            "retainImages": False,
            "notice": (
                "（视觉模型调用失败，图片内容未能分析："
                f"{summarize_text(str(exc), 200)}。原始图片不会保留；请检查所选视觉模型配置后重新附图。）"
            ),
        }
    result = ensure_dict(raw)
    status = str(result.get("status") or "").strip() or "error"
    if status == "analyzed":
        text = summarize_text(str(result.get("text") or ""), RUNTIME_VISION_ANALYSIS_MAX_CHARS)
        usage = ensure_dict(result.get("usage"))
        return {
            **base,
            "status": "analyzed",
            "text": text,
            "provider": str(result.get("provider") or ""),
            "providerLabel": str(result.get("providerLabel") or result.get("provider_label") or ""),
            "model": str(result.get("model") or ""),
            "source": str(result.get("source") or "visionProfile"),
            "usage": usage,
        }
    if status == "error":
        error_type = str(result.get("errorType") or result.get("error_type") or "provider_failure")
        retryable = bool(result.get("retryable")) and error_type == "transient_provider_failure"
        retain_images = retryable and bool(result.get("retainImages") or result.get("retain_images"))
        error = summarize_text(str(result.get("error") or "Visual provider request failed."), 500)
        retry_notice = (
            "图片已保留，可在稍后重试同一视觉请求。"
            if retain_images
            else "原始图片已从回灌上下文丢弃；如需重试请重新附图。"
        )
        return {
            **base,
            "status": "error",
            "error": error,
            "errorType": error_type,
            "retryable": retryable,
            "retainImages": retain_images,
            "provider": str(result.get("provider") or ""),
            "providerLabel": str(result.get("providerLabel") or result.get("provider_label") or ""),
            "model": str(result.get("model") or ""),
            "source": str(result.get("source") or ""),
            "notice": f"（所选视觉 Provider/模型请求失败：{summarize_text(error, 200)}。{retry_notice}）",
        }
    reason = str(result.get("reason") or "no_vision_model")
    return {
        **base,
        "status": "unconfigured",
        "reason": reason,
        "notice": (
            "（当前主模型无法识图，也没有配置可用的视觉模型：本轮附带的图片没有被读取。"
            "可在 设置 > 模型与 Provider 里配置一个视觉模型，之后图片会自动交给它分析。）"
        ),
    }
