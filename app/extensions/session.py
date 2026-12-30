from flask import Flask, Request, g
from flask.sessions import SecureCookieSession, SecureCookieSessionInterface
from itsdangerous import BadSignature, SignatureExpired

# Marks a session as having already been given a one-off extension to the idle timeout below, so that a session
# that predates this feature (and so was never subject to any idle timeout) isn't granted a fresh extension every
# single time it's found to be expired.
IDLE_TIMEOUT_MIGRATED_SESSION_KEY = "idle_timeout_migrated"


class IdleTimeoutSessionInterface(SecureCookieSessionInterface):
    """Extends Flask's default session cookie handling to distinguish a session that has idled out from one that
    was never signed in.

    Flask already rejects a session cookie whose signature is older than `PERMANENT_SESSION_LIFETIME`, but it does
    so silently - the request just proceeds as if no cookie had ever been sent, with no way to tell "this session
    just expired" apart from "this visitor was never signed in". We need that distinction to show a specific
    "you've been signed out" page only in the former case, so we intercept the `SignatureExpired` exception that
    Flask would otherwise treat the same as any other invalid cookie.
    """

    def open_session(self, app: Flask, request: Request) -> SecureCookieSession | None:
        serializer = self.get_signing_serializer(app)
        if serializer is None:
            return None

        cookie_value = request.cookies.get(self.get_cookie_name(app))
        if not cookie_value:
            return self.session_class()

        max_age = int(app.permanent_session_lifetime.total_seconds())
        try:
            data = serializer.loads(cookie_value, max_age=max_age)
            return self.session_class(data)
        except SignatureExpired as e:
            data = serializer.load_payload(e.payload) if e.payload is not None else {}

            if "_user_id" not in data:
                # This cookie was never a signed-in session, so there's no sign-out to announce;
                # treat it the same as if no cookie had been sent at all.
                return self.session_class()

            if IDLE_TIMEOUT_MIGRATED_SESSION_KEY not in data:
                # A session that predates this feature won't have been given this one-off extension yet. Restore
                # it and mark it modified, so it's re-signed with a fresh timestamp on this response - giving it a
                # full idle timeout window starting now, rather than signing the user out on the spot.
                data[IDLE_TIMEOUT_MIGRATED_SESSION_KEY] = True
                session = self.session_class(data)
                session.modified = True
                return session

            g.session_expired = True
            return self.session_class()
        except BadSignature:
            return self.session_class()
