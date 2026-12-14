"""QQ 社交动作（主页赞 / 空间）：单次授权确认门 + 执行服务 + social_actions 记录。"""

from app.integrations.qq_social.confirmation import (
    SocialActionConfirmation,
    SocialActionConfirmationStore,
    SocialActionOutcome,
    arguments_hash,
)

__all__ = [
    "SocialActionConfirmation",
    "SocialActionConfirmationStore",
    "SocialActionOutcome",
    "arguments_hash",
]
