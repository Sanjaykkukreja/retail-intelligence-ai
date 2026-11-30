"""The door: who is signed in, and are they allowed in. See retail_intel/platform/access.py for the model."""
from __future__ import annotations

import streamlit as st

from retail_intel.platform import access
from style import MARK, esc


def _sso_configured() -> bool:
    try:
        return "auth" in st.secrets
    except Exception:
        return False


def _door(title: str, text: str) -> None:
    st.markdown(f'<div style="max-width:420px;margin:12vh auto 0;text-align:center">{MARK}'
                f'<div style="font-size:1.5rem;font-weight:700;margin:14px 0 6px">Retail <span style="color:#E8590C">'
                f'Intelligence</span></div><div style="font-weight:600;margin-bottom:6px">{esc(title)}</div>'
                f'<div style="color:#6B6A65;font-size:.92rem">{esc(text)}</div></div>', unsafe_allow_html=True)


COOKIE = "ri_signin"
_STORE = None


def _browser(action: str, key: str, value: str = "", days: int = 0, nonce: str = "") -> dict | None:
    """Talk to the browser's own storage (app/components/browser_store). Returns the browser's answer, or None
    until it has answered (the first run after a page load). Streamlit Community Cloud strips cookies before they
    reach the app, so the browser itself reads the token and hands it over."""
    global _STORE
    try:
        import streamlit.components.v1 as components
        from pathlib import Path
        if _STORE is None:
            _STORE = components.declare_component("browser_store", path=str(Path(__file__).parent / "components" / "browser_store"))
        r = _STORE(action=action, name=COOKIE, value=value, days=days, nonce=nonce, key=key, default=None)
    except Exception:                                   # no browser storage here: answer "nothing remembered" now,
        return dict(action=action, nonce=nonce, value="", ok=False)   # so the sign-in page never waits for it
    return r if isinstance(r, dict) and r.get("action") == action else None


def _cookie() -> tuple[bool, str | None]:
    """The remembered-browser token: from the browser's own storage; else from the request's cookies (works when the
    app runs on our own server, not on Community Cloud). Returns (known, token): known is False while the browser
    has not answered yet (the first run after the page loads), so the caller can wait instead of showing the form."""
    n = str(st.session_state.get("_get_n", 0))          # a new key after sign-out, so an old answer is never reused
    r = _browser("get", "bs_get" + n, nonce=n)
    answered = bool(r and r.get("nonce") == n)
    if answered and r.get("value"):
        return True, r["value"]
    try:
        v = st.context.cookies.get(COOKIE)
        if isinstance(v, str) and v:
            return True, v
    except Exception:
        pass
    return answered, None


def _write_cookie(value: str, days: int) -> None:
    """Ask the browser to remember (or forget) the token. Kept on the page until the browser confirms, so a quick
    rerun cannot drop it. (Safari keeps script-set storage for at most 7 days without a visit; each visit renews it.)"""
    nonce = (value or "clear")[:12]
    action = "set" if days > 0 and value else "clear"
    r = _browser(action, f"bs_{action}", value, days, nonce)
    if r and r.get("ok") and r.get("nonce") == nonce:
        st.session_state.pop("_set_cookie", None) if action == "set" else st.session_state.pop("_clear_cookie", None)


def sign_out(conn, persist=None) -> None:
    """End this browser's sign-in on the server and in the browser."""
    access.end_session(conn, st.session_state.get("_token"))
    if persist:
        persist()
    for k in ("_user", "_token", "_pending", "_set_cookie"):
        st.session_state.pop(k, None)
    st.session_state["_clear_cookie"] = True
    st.session_state["_get_n"] = st.session_state.get("_get_n", 0) + 1


def _finish(conn, user: dict, keep: bool, persist=None) -> None:
    st.session_state["_user"] = {k: user[k] for k in ("email", "name", "role")}
    if keep:
        tok = access.start_session(conn, user["email"])
        st.session_state["_token"] = tok
        st.session_state["_set_cookie"] = tok
    if persist:
        persist()
    st.rerun()


def _accounts(conn, company: str, persist=None) -> dict:
    """Our own sign-in: email and password; first password changed on first sign-in; remembered browsers."""
    if st.session_state.get("_set_cookie"):                           # remember this browser (until confirmed)
        _write_cookie(st.session_state["_set_cookie"], access.REMEMBER_DAYS)
    if st.session_state.get("_clear_cookie"):                         # signed out: forget it (until confirmed)
        _write_cookie("", 0)
    if st.session_state.get("_user"):
        return dict(st.session_state["_user"])
    if not st.session_state.get("_clear_cookie"):
        known, tok = _cookie()
        if not known and not st.session_state.get("_skip_wait"):
            # The browser has not said yet whether it remembers you (it answers a moment after the page loads).
            # Wait for that answer here instead of flashing the sign-in form and then jumping past it.
            _door("Signing you in...", "Checking whether this browser remembers you.")
            _, mid, _ = st.columns([1, 1.4, 1])
            if mid.button("Sign in with a password instead", type="tertiary", width="stretch", key="gate_skip"):
                st.session_state["_skip_wait"] = True
                st.rerun()
            st.stop()
        u = access.session_user(conn, tok)                             # a browser that was told to remember
        if u and not u["must_change"]:
            st.session_state["_user"] = {k: u[k] for k in ("email", "name", "role")}
            st.session_state["_token"] = tok
            st.session_state["_set_cookie"] = tok                      # renew (keeps Safari's 7-day limit rolling)
            if persist:
                persist()
            st.rerun()
            return dict(st.session_state["_user"])

    pending = st.session_state.get("_pending")
    _, mid, _ = st.columns([1, 1.4, 1])
    if pending:                                                       # first sign-in: choose your own password
        _door("Choose your own password", f"Signed in as {pending['email']}. Your first password was only for today.")
        with mid.form("gate_new"):
            p1 = st.text_input("New password", type="password")
            p2 = st.text_input("New password again", type="password")
            st.caption(f"At least {access.MIN_PASSWORD} characters, upper- and lower-case letters and a number.")
            if st.form_submit_button("Save and continue", type="primary", width="stretch"):
                if p1 != p2:
                    st.error("The two passwords are not the same.")
                else:
                    try:
                        access.set_password(conn, pending["email"], p1)
                        st.session_state.pop("_pending")
                        _finish(conn, pending, pending.get("_keep", True), persist)
                    except ValueError as e:
                        st.error(f"Please {e}.")
        st.stop()

    _door(f"Sign in to {company}", "Use the email and password your admin gave you.")
    with mid.form("gate_login"):
        email = st.text_input("Email", autocomplete="email")
        pw = st.text_input("Password", type="password")
        keep = st.checkbox("Keep me signed in on this browser", value=True)
        if st.form_submit_button("Sign in", type="primary", width="stretch"):
            user, why = access.sign_in(conn, email, pw)
            if persist:
                persist()
            if user is None:
                st.error(why)
            elif user.get("must_change"):
                st.session_state["_pending"] = dict(user, _keep=keep)
                st.rerun()
            else:
                _finish(conn, user, keep, persist)
    mid.caption("New here? Your admin adds you and gives you a first password. Forgot it? Ask your admin to reset it.")
    st.stop()


def sign_in(conn, company: str, persist=None) -> tuple[dict, str]:
    """Returns (user, mode) or stops the page at the door."""
    m = access.mode(_sso_configured())
    if m == "accounts":
        return _accounts(conn, company, persist), m
    if m == "sso":
        if not st.user.is_logged_in:
            _door(f"Sign in to {company}", "Use your work Google account. Only people your admin has added can enter.")
            _, mid, _ = st.columns([1, 1.2, 1])
            mid.button("Sign in with Google", type="primary", on_click=st.login, width="stretch", key="gate_login")
            st.stop()
        user = access.member(conn, getattr(st.user, "email", ""))
        if user is None:
            _door("You are not on the list yet", f"{getattr(st.user, 'email', '')} is not a member of {company}. "
                  "Ask your admin to add you (Agents and data, People and access).")
            _, mid, _ = st.columns([1, 1.2, 1])
            mid.button("Sign out", on_click=st.logout, width="stretch", key="gate_out")
            st.stop()
        user["name"] = user["name"] or getattr(st.user, "name", "") or ""
        return user, m
    if m == "password":
        if not st.session_state.get("_gate_ok"):
            _door(f"{company}", "Enter the password you were given.")
            _, mid, _ = st.columns([1, 1.2, 1])
            with mid.form("gate"):
                pw = st.text_input("Password", type="password")
                if st.form_submit_button("Enter", type="primary", width="stretch"):
                    if access.check_password(pw):
                        st.session_state["_gate_ok"] = True
                        st.rerun()
                    st.error("That password is not right.")
            st.stop()
        return access.shared_user(), m
    return dict(access.DEMO_USER), m
