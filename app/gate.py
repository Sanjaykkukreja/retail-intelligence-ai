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


def sign_in(conn, company: str) -> tuple[dict, str]:
    """Returns (user, mode) or stops the page at the door."""
    m = access.mode(_sso_configured())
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
