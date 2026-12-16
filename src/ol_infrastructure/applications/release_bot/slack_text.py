"""Slack mrkdwn escaping, shared by every module that posts text to Slack."""


def escape(text: object) -> str:
    """Escape the three characters Slack mrkdwn treats as control syntax."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
