"""Request-capture, paste and tunnel services used to move data or payloads.

The CoreDNS lookup alerts (grafana_alerting/log_rules/exfil_dns.py) and the DNS
firewall (infrastructure/aws/network/edge_blocks.py) both read these lists. Each
is a registered domain and also covers its subdomains. Add an incident's
exfiltration and staging domains to one of the two.

PASTE_DOMAINS are treated more gently where learner notebooks run, because a
learner can reach a paste site for ordinary reasons.
"""

PASTE_DOMAINS = (
    "0x0.st",
    "catbox.moe",
    "dpaste.com",
    "file.io",
    "gofile.io",
    "ix.io",
    "paste.ee",
    "paste.rs",
    "pastebin.com",
    "rentry.co",
    "temp.sh",
    "termbin.com",
    "tmpfiles.org",
    "transfer.sh",
)
CAPTURE_AND_TUNNEL_DOMAINS = (
    # Request capture
    "beeceptor.com",
    "pipedream.net",
    "requestbin.com",
    "requestbin.net",
    "requestcatcher.com",
    "requestrepo.com",
    "webhook.site",
    # Out-of-band interaction servers (interactsh, Burp Collaborator, dnslog)
    "burpcollaborator.net",
    "dnslog.cn",
    "interact.sh",
    "oast.fun",
    "oast.live",
    "oast.me",
    "oast.online",
    "oast.pro",
    "oast.site",
    "oastify.com",
    # Tunnels
    "bore.pub",
    "devtunnels.ms",
    "lhr.life",
    "localhost.run",
    "loca.lt",
    "ngrok-free.app",
    "ngrok-free.dev",
    "ngrok.app",
    "ngrok.dev",
    "ngrok.io",
    "pinggy.link",
    "serveo.net",
    "serveousercontent.com",
    "trycloudflare.com",
)
EXFILTRATION_DOMAINS = PASTE_DOMAINS + CAPTURE_AND_TUNNEL_DOMAINS
