"""Public-safe classification of provider balance and quota errors."""

QUOTA_MESSAGE = "模型服务额度不足，请联系管理员恢复额度后重试"
QUOTA_CODES = ("insufficient_balance_error", "insufficient_quota")


def is_quota_error(error: Exception) -> bool:
    if getattr(error, "status_code", None) == 402:
        return True
    body = getattr(error, "body", None)
    if not isinstance(body, dict):
        return False
    detail = body.get("error", body)
    return isinstance(detail, dict) and (
        detail.get("code") in QUOTA_CODES or detail.get("type") in QUOTA_CODES
    )
