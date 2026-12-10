"""Slack mrkdwn helpers shared by the release bot's modules."""


def slack_escape(text: str) -> str:
    """Escape the three characters Slack mrkdwn treats as control syntax."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
