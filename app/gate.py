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


def _cookie() -> str | None:
    """The remembered-browser token, read from the request (Streamlit's read-only cookie view)."""
    try:
        v = st.context.cookies.get(COOKIE)
        return v if isinstance(v, str) and v else None
    except Exception:
        return None


def _write_cookie(value: str, days: int) -> None:
    """Browsers keep the token for 'keep me signed in'. Streamlit cannot set cookies itself, so a tiny script on the
    page does it. (Safari keeps script-set cookies for at most 7 days; each visit renews it.)"""
    import streamlit.components.v1 as components
    expiry = "'Thu, 01 Jan 1970 00:00:00 GMT'" if days <= 0 else "d.toUTCString()"
    js = ("<script>(function(){var d=new Date();d.setTime(d.getTime()+" + str(max(days, 0)) + "*864e5);"
          "var e=" + expiry + ";"
          "try{window.parent.document.cookie='" + COOKIE + "=" + value + "; expires='+e+'; path=/; SameSite=Lax; Secure';}"
          "catch(x){}})();</script>")
    components.html(js, height=0)


def sign_out(conn, persist=None) -> None:
    """End this browser's sign-in on the server and in the browser."""
    access.end_session(conn, st.session_state.get("_token") or _cookie())
    if persist:
        persist()
    for k in ("_user", "_token", "_pending", "_set_cookie"):
        st.session_state.pop(k, None)
    st.session_state["_clear_cookie"] = True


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
    if st.session_state.get("_set_cookie"):                           # just signed in with 'keep me signed in'
        _write_cookie(st.session_state.pop("_set_cookie"), access.REMEMBER_DAYS)
    if st.session_state.get("_user"):
        return dict(st.session_state["_user"])
    if not st.session_state.get("_clear_cookie"):
        u = access.session_user(conn, _cookie())                       # a browser that was told to remember
        if u and not u["must_change"]:
            st.session_state["_user"] = {k: u[k] for k in ("email", "name", "role")}
            st.session_state["_token"] = _cookie()
            _write_cookie(_cookie(), access.REMEMBER_DAYS)             # renew (keeps Safari's 7-day limit rolling)
            return dict(st.session_state["_user"])
    else:
        _write_cookie("", 0)
        st.session_state.pop("_clear_cookie", None)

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
