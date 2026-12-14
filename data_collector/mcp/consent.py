"""HTML for the OAuth sign-in and consent screens (server-rendered, no external assets).

Every interpolated value is HTML-escaped. Pages are sent with anti-framing headers.
No `form-action` CSP: browsers apply it to the post-submit redirect, which must reach the
client's redirect_uri (claude.ai, chatgpt.com, or a loopback listener).
"""

from __future__ import annotations

import html
from typing import Any

from data_collector.infrastructure.oauth import WRITE_OAUTH_SCOPES

SCOPE_WORDS: dict[str, str] = {
    "workspace:read": "See the workspace and its projects",
    "collection:read": "See collections, their fields and schemas",
    "collection:manage": "Create and manage projects and collections",
    "sources:manage": "Configure data sources and connect them to collections",
    "indexes:read": "Inspect MongoDB indexes and record query plans",
    "indexes:manage": "Create or drop collection indexes after explicit confirmation",
    "records:read": "Read records and run counts, breakdowns and charts",
    "records:write": "Create and change records",
    "records:delete": "Delete records (each delete needs a separate confirmation step)",
    "jobs:read": "See import and export jobs",
    "jobs:create": "Start imports and exports",
    "export:read": "Export data",
}

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}

_CSS = """
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#f4f5f7;
color:#1c1e21;margin:0;padding:32px 16px}
.card{max-width:460px;margin:0 auto;background:#fff;border:1px solid #dcdfe4;border-radius:12px;
padding:28px;box-shadow:0 2px 10px rgba(0,0,0,.05)}
h1{font-size:20px;margin:0 0 4px}.muted{color:#5f6368;font-size:13px}
.app{font-size:15px;margin:16px 0}.app strong{font-size:16px}
ul{padding-left:20px;margin:8px 0 16px}li{margin:4px 0;font-size:14px}
.badge{display:inline-block;border-radius:999px;padding:2px 10px;font-size:12px;font-weight:600}
.ro{background:#e6f4ea;color:#137333}.rw{background:#fef7e0;color:#b06000}
label{display:block;font-size:13px;font-weight:600;margin:12px 0 4px}
input[type=email],input[type=password],select{width:100%;box-sizing:border-box;padding:9px 10px;
border:1px solid #c4c7cc;border-radius:8px;font-size:14px}
.check{display:flex;gap:8px;align-items:flex-start;font-weight:400;margin:8px 0}
fieldset{border:1px solid #dcdfe4;border-radius:8px;margin:16px 0;padding:4px 12px}
legend{font-size:13px;font-weight:600}.check:has(input:disabled){opacity:.6}
.row{display:flex;gap:8px;margin-top:20px}
button{flex:1;padding:10px;border-radius:8px;border:1px solid #c4c7cc;background:#fff;
font-size:14px;cursor:pointer}button.primary{background:#1a73e8;border-color:#1a73e8;color:#fff}
.err{background:#fce8e6;color:#a50e0e;border-radius:8px;padding:8px 10px;font-size:13px}
code{font-size:12px;background:#f1f3f4;padding:1px 4px;border-radius:4px}
"""


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _page(title: str, body: str) -> str:
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{_e(title)}</title><style>{_CSS}</style></head>"
        f"<body><div class='card'>{body}</div></body></html>"
    )


def _hidden(fields: dict[str, str]) -> str:
    return "".join(
        f"<input type='hidden' name='{_e(k)}' value='{_e(v)}'/>" for k, v in fields.items()
    )


def _scope_list(scopes: list[str]) -> str:
    return "".join(f"<li>{_e(SCOPE_WORDS.get(s, s))}</li>" for s in scopes)


def access_level(scopes: list[str], writes_enabled: bool) -> tuple[bool, str]:
    """(is_write, explanation) for the scopes actually effective on this server."""
    wants_write = any(s in WRITE_OAUTH_SCOPES for s in scopes)
    if wants_write and writes_enabled:
        return True, "Can change data (only if you allow it below)"
    if wants_write:
        return False, "Read-only: this server does not accept changes from AI clients"
    return False, "Read-only"


def render_signin(
    *,
    client_name: str,
    redirect_host: str,
    scopes: list[str],
    writes_enabled: bool,
    hidden: dict[str, str],
    csrf_token: str,
    error: str | None = None,
    can_choose_additional: bool = False,
) -> str:
    is_write, level = access_level(scopes, writes_enabled)
    badge = f"<span class='badge {'rw' if is_write else 'ro'}'>{_e(level)}</span>"
    err = f"<p class='err'>{_e(error)}</p>" if error else ""
    if can_choose_additional:
        badge = "<span class='muted'>Choose access permissions after signing in.</span>"
    body = (
        "<h1>Authorize MCP Client</h1>"
        "<p class='muted'>Sign in to Data Collector to review and approve access.</p>"
        f"<p class='app'><strong>{_e(client_name)}</strong><br/>"
        f"<span class='muted'>will return to <code>{_e(redirect_host)}</code></span></p>"
        f"<p>It asks to:</p><ul>{_scope_list(scopes)}</ul><p>{badge}</p>{err}"
        "<form method='post' action='/oauth/authorize'>"
        f"{_hidden({**hidden, 'csrf_token': csrf_token, 'step': 'login'})}"
        "<label for='email'>Email</label>"
        "<input id='email' name='email' type='email' autocomplete='username' required/>"
        "<label for='password'>Password</label>"
        "<input id='password' name='password' type='password' autocomplete='current-password'"
        " required/>"
        "<div class='row'><button type='submit' name='consent' value='deny' formnovalidate>"
        "Deny</button>"
        "<button class='primary' type='submit' name='consent' value='continue'>"
        "Continue</button></div></form>"
    )
    return _page("Authorize MCP Client", body)


def render_consent(
    *,
    client_name: str,
    redirect_host: str,
    email: str,
    scopes: list[str],
    writes_enabled: bool,
    workspaces: list[dict[str, Any]],
    workspace_scopes: dict[str, set[str]],
    workspace_id: str,
    selected: set[str],
    ticket: str,
    csrf_token: str,
    nonce: str,
    error: str | None = None,
) -> str:
    allowed = workspace_scopes[workspace_id]
    options = "".join(
        f"<option value='{_e(w['id'])}' "
        f"data-scopes='{_e(' '.join(sorted(workspace_scopes[w['id']])))}'"
        f"{' selected' if w['id'] == workspace_id else ''}>"
        f"{_e(w['name'])} ({_e(w['slug'])}) · {_e(w['role'])}</option>"
        for w in workspaces
    )

    def scope_group(title: str, *, write: bool) -> str:
        items = []
        for scope in scopes:
            if (scope in WRITE_OAUTH_SCOPES) != write:
                continue
            checked = " checked" if scope in selected and scope in allowed else ""
            disabled = " disabled" if scope not in allowed else ""
            items.append(
                f"<label class='check'><input type='checkbox' name='grant_{_e(scope)}'"
                f" value='on' data-permission='{_e(scope)}'{checked}{disabled}/>"
                f"<span>{_e(SCOPE_WORDS.get(scope, scope))} "
                f"<code>{_e(scope)}</code></span></label>"
            )
        return f"<fieldset><legend>{title}</legend>{''.join(items)}</fieldset>" if items else ""

    notice = (
        "<p class='muted'>Read-only: OAuth writes are disabled on this server. "
        "A deployment administrator can enable them on the MCP settings page.</p>"
        if not writes_enabled else ""
    )
    err = f"<p class='err' role='alert'>{_e(error)}</p>" if error else ""
    body = (
        "<h1>Allow access?</h1>"
        f"<p class='muted'>Signed in as {_e(email)}</p>"
        f"<p class='app'><strong>{_e(client_name)}</strong><br/>"
        f"<span class='muted'>will return to <code>{_e(redirect_host)}</code></span></p>{err}"
        "<form method='post' action='/oauth/authorize'>"
        f"{_hidden({'csrf_token': csrf_token, 'step': 'consent', 'ticket': ticket,
                    'scope_selection': 'individual'})}"
        "<label for='workspace_id'>Workspace it can access</label>"
        f"<select id='workspace_id' name='workspace_id' required>{options}</select>"
        "<p class='muted'>Choose the individual permissions to grant. "
        "Your workspace role determines which are available.</p>"
        f"{scope_group('Read permissions', write=False)}"
        f"{scope_group('Write permissions', write=True)}{notice}"
        "<p class='muted'>You can disconnect this client at any time on the MCP page.</p>"
        "<div class='row'><button type='submit' name='consent' value='deny'>Deny</button>"
        "<button class='primary' type='submit' name='consent' value='approve'>Approve</button>"
        "</div></form>"
        f"<script nonce='{_e(nonce)}'>"
        "const workspace=document.getElementById('workspace_id');"
        "workspace.addEventListener('change',()=>{"
        "const allowed=new Set(workspace.selectedOptions[0].dataset.scopes.split(' '));"
        "for(const input of document.querySelectorAll('input[data-permission]')){"
        "input.disabled=!allowed.has(input.dataset.permission);"
        "if(input.disabled)input.checked=false;"
        "}});</script>"
    )
    return _page("Allow access?", body)


def render_message(title: str, message: str) -> str:
    return _page(title, f"<h1>{_e(title)}</h1><p>{_e(message)}</p>")
