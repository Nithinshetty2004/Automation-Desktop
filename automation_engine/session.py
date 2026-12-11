class SessionLost(Exception):
    """The portal session ended; log in again and restart from the top."""


class StopRun(RuntimeError):
    """Stop the whole batch and report, never continue blindly."""


def session_lost(page):
    try:
        url = getattr(page, "url", None)
        if isinstance(url, str):
            low = url.lower()
            if "users/login" in low or "sessiontimeout" in low:
                return True
        try:
            if (
                page.locator("#user_name").is_visible() is True
                and page.locator("#txtCaptcha").is_visible() is True
            ):
                return True
        except Exception:
            pass
        return not page.evaluate("sessionStorage.getItem('token')")
    except Exception:
        return False
