"""
MaxHealth outbound email branding: the MaxHealth email shell (header logo, card, footer) and the corporate
signature. The images ship with this backend (app/assets/email) and travel inside each email as inline
attachments, so nothing is loaded from another MaxHealth system when the email is opened.
"""
from __future__ import annotations

import base64
import html
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List

ASSET_DIR = Path(__file__).resolve().parent.parent / "assets" / "email"

# content id → bundled file
_IMAGES = {
    "mh-logo": "maxhealth-mail-template-logo.png",
    "mh-icon-email": "image001.png",
    "mh-icon-web": "image002.png",
    "mh-icon-linkedin": "image003.png",
    "mh-icon-facebook": "image004.png",
    "mh-icon-instagram": "image005.png",
    "mh-banner": "image007.png",
    "mh-partner-logos": "image008.png",
}

LOGO_URL = "cid:mh-logo"
ICON_EMAIL = "cid:mh-icon-email"
ICON_WEB = "cid:mh-icon-web"
ICON_LINKEDIN = "cid:mh-icon-linkedin"
ICON_FACEBOOK = "cid:mh-icon-facebook"
ICON_INSTAGRAM = "cid:mh-icon-instagram"
BANNER_SRC = "cid:mh-banner"
LOGOS_SRC = "cid:mh-partner-logos"

WEB_HREF = "https://www.maxhealth.ae/"
LINKEDIN_HREF = "https://www.linkedin.com/company/maxhealthae/"
FACEBOOK_HREF = "https://www.facebook.com/maxhealth.ae"
INSTAGRAM_HREF = "https://www.instagram.com/maxhealth.ae/"
DEFAULT_MAIL = "webadmin@maxhealth.ae"
VOICE = "(+971) 4 2693030"
MOBILE = "(+971) 54 3088702"

_BRAND_MARKERS = (
    LOGO_URL,
    BANNER_SRC,
    # emails branded before the images were bundled
    "maxhealth-mail-template-logo.png",
    "crm.maxhealth.ae/image007.png",
    "crm.maxhealth.ae/image008.png",
)


@lru_cache(maxsize=None)
def _image_b64(filename: str) -> str:
    return base64.b64encode((ASSET_DIR / filename).read_bytes()).decode("ascii")


def inline_brand_images(body_html: str) -> List[Dict[str, Any]]:
    """Inline attachments for the brand images the email refers to (cid:…); send them with the email."""
    return [
        {"filename": filename, "content_type": "image/png", "content_b64": _image_b64(filename),
         "content_id": cid, "is_inline": True}
        for cid, filename in _IMAGES.items()
        if f"cid:{cid}" in (body_html or "") and (ASSET_DIR / filename).is_file()
    ]


def team_signature_html(
    assistant_name: str = "Max AI",
    title: str = "Individual Health Insurance",
    email_href: str = DEFAULT_MAIL,
) -> str:
    """Corporate sign-off used across MaxHealth outbound (logo strip + disclaimer)."""
    name = html.escape(assistant_name or "Max AI")
    role = html.escape(title or "Individual Health Insurance")
    mail = html.escape(email_href or DEFAULT_MAIL)
    return f"""<div id="mh-team-signature" lang="en-AE" style="word-wrap:break-word;font-family:Arial,sans-serif;margin-top:18px;">
<p style="margin:0;"><strong><span style="font-size:10pt;font-family:Arial,sans-serif;color:#8f7027;">{name}</span></strong></p>
<p style="margin:0;background:white;"><strong><span style="font-size:10pt;font-family:Arial,sans-serif;color:#3d517f;">{role} &ndash;&nbsp;</span></strong><strong><span style="font-size:10pt;font-family:Arial,sans-serif;color:#195c88;">Max</span></strong><strong><span style="font-size:10pt;font-family:Arial,sans-serif;color:#8dc63f;">Health&nbsp;&nbsp;</span></strong></p>
<p style="margin:0;background:white;">&nbsp;</p>
<p style="margin:0;background:white;"><strong><span style="font-size:10pt;font-family:Arial,sans-serif;color:#3d517f;">Voice &nbsp; {html.escape(VOICE)}<br/>Mobile {html.escape(MOBILE)}</span></strong></p>
<p style="margin:0;background:white;">&nbsp;</p>
<p style="margin:0;background:white;">
<a href="mailto:{mail}"><img src="{ICON_EMAIL}" width="51" height="49" border="0" alt="Email" style="text-decoration:none;"/></a><a href="{WEB_HREF}" target="_blank"><img src="{ICON_WEB}" width="51" height="49" border="0" alt="Website" style="text-decoration:none;"/></a><a href="{LINKEDIN_HREF}" target="_blank"><img src="{ICON_LINKEDIN}" width="51" height="49" border="0" alt="LinkedIn" style="text-decoration:none;"/></a><a href="{FACEBOOK_HREF}" target="_blank"><img src="{ICON_FACEBOOK}" width="51" height="49" border="0" alt="Facebook" style="text-decoration:none;"/></a><a href="{INSTAGRAM_HREF}" target="_blank"><img src="{ICON_INSTAGRAM}" width="51" height="49" border="0" alt="Instagram" style="text-decoration:none;"/></a>
</p>
<p style="margin:0;background:white;">&nbsp;</p>
<p style="margin:0;background:white;"><img src="{BANNER_SRC}" alt="MaxHealth" width="485" height="264" border="0" style="width:5.0486in;height:2.75in;max-width:100%;height:auto;"/></p>
<p style="margin:0;background:white;">&nbsp;</p>
<p style="margin:0;background:white;font-family:arial,helvetica,sans-serif;"><strong><span style="font-size:10pt;color:#195c88;">Max</span></strong><strong><span style="font-size:10pt;color:#8dc63f;">Health&nbsp;</span></strong><strong><span style="font-size:10pt;color:#3d517f;">Plans are issued and insured by Dubai Insurance Company psc,</span></strong></p>
<p style="margin:0;background:white;font-family:arial,helvetica,sans-serif;"><strong><span style="font-size:10pt;color:#3d517f;">licensed by the UAE Central Bank, registration number 4.&nbsp;<br/>Registered office at Dubai Insurance Company, PO Box 3027, Dubai, UAE</span></strong></p>
<p style="margin:0;background:white;">&nbsp;</p>
<p style="margin:0;background:white;"><img src="{LOGOS_SRC}" width="489" height="112" border="0" alt="Partner logos" style="width:5.0902in;height:1.1666in;max-width:100%;height:auto;"/></p>
<p style="margin:0;background:white;">&nbsp;</p>
<p style="margin:0;background:white;"><strong><span style="font-size:11pt;font-family:Calibri,sans-serif;color:#3d517f;">________________________________________________________________________________________________________________</span></strong></p>
<p style="margin:0;background:white;"><strong><span style="font-size:8pt;font-family:Arial,sans-serif;color:#3d517f;">The information contained in this communication is intended solely for the use of the individual or entity to whom it is addressed and others authorized to receive it. It may contain confidential or legally privileged information. If you are not the intended recipient you are hereby notified that any disclosure, copying, distribution or taking any action in reliance on the contents of this information is strictly prohibited and may be unlawful. If you have received this communication in error, please notify us immediately by responding to this email and then delete it from your system. Dubai Insurance Company is neither liable for the proper and complete transmission of the information contained in this communication nor for any delay in its receipt.</span></strong></p>
</div>"""


def wrap_maxhealth_email(body_html: str, subject: str = "", include_team_signature: bool = False) -> str:
    """
    Full HTML email in the MaxHealth notification layout:
    grey canvas → white card → logo → subject → body (+ optional corporate signature) → © footer.
    """
    if not body_html:
        return body_html
    if any(m in body_html for m in _BRAND_MARKERS):
        return body_html

    year = datetime.now(timezone.utc).year
    subject_block = ""
    if subject:
        subject_block = (
            f'<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#3c517f;'
            f'line-height:1.6;text-align:center;">{html.escape(subject)}</div>'
        )

    signature_block = ""
    if include_team_signature and "mh-team-signature" not in body_html:
        signature_block = (
            '<div style="margin-top:26px;padding-top:14px;border-top:1px solid #e5e7eb;">'
            f"{team_signature_html()}"
            "</div>"
        )

    return f"""<!doctype html>
<html>
<head>
  <meta charset="UTF-8"/>
  <meta http-equiv="X-UA-Compatible" content="IE=edge"/>
  <meta name="viewport" content="width=device-width, initial-scale=1.0"/>
  <title>Email Notification</title>
</head>
<body style="margin:0;padding:0;background-color:#eef2f7;font-family:Arial,Helvetica,sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background-color:#eef2f7;padding:25px 0">
  <tr>
    <td align="center">
      <table width="620" cellpadding="0" cellspacing="0" style="background:#ffffff;border-radius:6px;overflow:hidden">
        <tr>
          <td align="center" style="padding:22px 20px 10px">
            <img src="{LOGO_URL}" height="55" alt="MaxHealth Logo" style="display:block;border:0;outline:none;text-decoration:none;"/>
          </td>
        </tr>
        <tr>
          <td align="center" style="padding-bottom:20px">{subject_block}</td>
        </tr>
        <tr>
          <td style="padding:28px;border-top:1px solid #e5e7eb;border-bottom:1px solid #e5e7eb;font-size:15px;color:#1f2937;line-height:23px;">
            <div style="font-family:Arial,Helvetica,sans-serif;font-size:10pt;color:#3c517f;line-height:1.6;">
              {body_html}
              {signature_block}
            </div>
          </td>
        </tr>
        <tr>
          <td style="padding:12px 25px 20px;font-size:11px;color:#9ca3af;text-align:center;">
            © {year} MaxHealth. All rights reserved.
          </td>
        </tr>
      </table>
    </td>
  </tr>
</table>
</body>
</html>"""
