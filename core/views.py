import re
import socket
import ssl
from datetime import datetime, timezone
from urllib.parse import urlparse

import dns.resolver
import requests
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

SECURITY_HEADERS = {
    "strict-transport-security": "HSTS",
    "content-security-policy": "CSP",
    "x-frame-options": "X-Frame-Options",
    "x-content-type-options": "X-Content-Type-Options",
    "referrer-policy": "Referrer-Policy",
}

TECH_SIGNATURES = {
    "cloudflare": ["cloudflare", "cf-ray"],
    "wordpress": ["wp-content", "wordpress"],
    "shopify": ["shopify", "x-shopify-stage"],
    "next.js": ["_next", "x-powered-by: next.js"],
    "react": ["react"],
    "nginx": ["nginx"],
    "apache": ["apache"],
}


def _normalize_url(raw_input: str) -> tuple[str, str]:
    raw = (raw_input or "").strip()
    if not raw:
        raise ValueError("Please enter a domain or URL.")
    if not raw.startswith(("http://", "https://")):
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    host = parsed.netloc.lower()
    if not host:
        raise ValueError("Invalid URL/domain.")
    return raw, host


def _grade_from_score(score: float) -> str:
    if score >= 97:
        return "A+"
    if score >= 93:
        return "A"
    if score >= 90:
        return "A-"
    if score >= 87:
        return "B+"
    if score >= 83:
        return "B"
    if score >= 80:
        return "B-"
    if score >= 77:
        return "C+"
    if score >= 73:
        return "C"
    if score >= 70:
        return "C-"
    if score >= 67:
        return "D+"
    if score >= 63:
        return "D"
    if score >= 60:
        return "D-"
    return "F"


def _check_dns(host: str) -> dict:
    checks = {"a": False, "mx": False, "ns": False}
    details = {}
    for rtype in ["A", "MX", "NS"]:
        try:
            answers = dns.resolver.resolve(host, rtype, lifetime=3)
            values = [str(a).rstrip(".") for a in answers][:3]
            details[rtype.lower()] = values
            checks[rtype.lower()] = True
        except Exception:
            details[rtype.lower()] = []
    score = round(sum(1 for ok in checks.values() if ok) / 3 * 100, 1)
    return {"score": score, "checks": checks, "details": details}


def _check_email_auth(host: str) -> dict:
    spf = False
    dmarc = False
    try:
        txt = dns.resolver.resolve(host, "TXT", lifetime=3)
        spf = any("v=spf1" in str(t).lower() for t in txt)
    except Exception:
        pass

    try:
        dmarc_txt = dns.resolver.resolve(f"_dmarc.{host}", "TXT", lifetime=3)
        dmarc = any("v=dmarc1" in str(t).lower() for t in dmarc_txt)
    except Exception:
        pass

    # Lightweight DKIM detection via common selector prefixes
    dkim_found = False
    for selector in ["default", "google", "selector1", "selector2", "k1"]:
        try:
            dns.resolver.resolve(f"{selector}._domainkey.{host}", "TXT", lifetime=2)
            dkim_found = True
            break
        except Exception:
            continue

    checks = {"spf": spf, "dmarc": dmarc, "dkim": dkim_found}
    score = round(sum(1 for ok in checks.values() if ok) / 3 * 100, 1)
    return {"score": score, "checks": checks}


def _check_ssl(host: str) -> dict:
    ctx = ssl.create_default_context()
    with socket.create_connection((host, 443), timeout=5) as sock:
        with ctx.wrap_socket(sock, server_hostname=host) as ssock:
            cert = ssock.getpeercert()

    not_after = cert.get("notAfter")
    expiry = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
    days_left = (expiry - datetime.now(timezone.utc)).days
    valid = days_left > 0

    if days_left >= 90:
        score = 100
    elif days_left >= 30:
        score = 80
    elif days_left >= 7:
        score = 60
    elif days_left > 0:
        score = 40
    else:
        score = 0

    return {
        "score": score,
        "valid": valid,
        "expires_at": expiry.isoformat(),
        "days_left": days_left,
        "issuer": dict(x[0] for x in cert.get("issuer", [])),
    }


def _check_http(url: str) -> dict:
    resp = requests.get(url, timeout=8, allow_redirects=True, headers={"User-Agent": "DomainGradeBot/1.0"})
    headers = {k.lower(): v for k, v in resp.headers.items()}

    header_hits = {label: bool(headers.get(h)) for h, label in SECURITY_HEADERS.items()}
    header_score = round(sum(1 for v in header_hits.values() if v) / len(SECURITY_HEADERS) * 100, 1)

    source = f"{resp.text[:5000]}\n" + "\n".join(f"{k}: {v}" for k, v in headers.items())
    source_l = source.lower()
    tech = []
    for name, signatures in TECH_SIGNATURES.items():
        if any(sig in source_l for sig in signatures):
            tech.append(name)

    ttfb_ms = int(resp.elapsed.total_seconds() * 1000)
    speed_score = max(0, min(100, 100 - (ttfb_ms - 150) * 0.12))

    return {
        "status_code": resp.status_code,
        "final_url": resp.url,
        "security_headers": {"score": header_score, "checks": header_hits},
        "tech_stack": sorted(set(tech))[:8],
        "speed": {"score": round(speed_score, 1), "ttfb_ms": ttfb_ms},
    }


def home(request):
    return render(request, "home.html")


@require_POST
def process(request):
    try:
        raw = request.POST.get("domain")
        url, host = _normalize_url(raw)

        dns_data = _check_dns(host)
        email_data = _check_email_auth(host)
        ssl_data = _check_ssl(host)
        http_data = _check_http(url)

        component_scores = {
            "dns": dns_data["score"],
            "email_auth": email_data["score"],
            "ssl": ssl_data["score"],
            "security_headers": http_data["security_headers"]["score"],
            "speed": http_data["speed"]["score"],
        }

        overall_score = round(sum(component_scores.values()) / len(component_scores), 1)
        overall_grade = _grade_from_score(overall_score)

        return JsonResponse(
            {
                "status": "ok",
                "domain": host,
                "overall": {"score": overall_score, "grade": overall_grade},
                "components": component_scores,
                "dns": dns_data,
                "email_auth": email_data,
                "ssl": ssl_data,
                "http": http_data,
            }
        )
    except Exception as e:
        return JsonResponse({"status": "error", "message": str(e)}, status=400)


def privacy(request):
    return render(request, "privacy.html")


def terms(request):
    return render(request, "terms.html")
