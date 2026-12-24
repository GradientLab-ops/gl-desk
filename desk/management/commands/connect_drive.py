import base64
import hashlib
import re
import secrets
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from desk import scrum


class Command(BaseCommand):
    help = "Sign in to Google once, so GL Desk can read the scrum notes that Google Meet saves."

    def handle(self, **options):
        if not (settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET and scrum.folder_id()):
            raise CommandError("First fill in GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and SCRUM_FOLDER in the .env file.")
        answer = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                query = parse_qs(urlsplit(self.path).query)
                if "state" in query:  # not the browser asking for an icon
                    answer.update({k: v[0] for k, v in query.items()})
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write("You can close this tab and go back to the terminal.".encode())

            def log_message(self, *args):
                pass  # the address holds a one-time code

        server = HTTPServer(("127.0.0.1", 0), Handler)
        server.timeout = 300
        redirect = f"http://127.0.0.1:{server.server_port}"
        state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": settings.GOOGLE_CLIENT_ID, "redirect_uri": redirect, "response_type": "code", "scope": scrum.SCOPE,
            "access_type": "offline", "prompt": "consent", "state": state, "code_challenge": challenge, "code_challenge_method": "S256",
        })
        self.stdout.write(f"Sign in with the account that hosts the scrum. If no browser opens, open this address:\n{url}\n")
        webbrowser.open(url)
        server.timed_out = False
        server.handle_timeout = lambda: setattr(server, "timed_out", True)
        while not answer and not server.timed_out:
            server.handle_request()
        server.server_close()
        if not answer:
            raise CommandError("Nobody signed in within five minutes. Please run this again.")
        if answer.get("state") != state or "code" not in answer:
            raise CommandError("Google did not give access. Please run this again and choose Allow.")
        try:
            token = scrum.token_request(grant_type="authorization_code", code=answer["code"], code_verifier=verifier, redirect_uri=redirect)
        except HTTPError as error:
            raise CommandError(f"Google refused the sign-in (error {error.code}). Check GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env.")
        if "refresh_token" not in token:
            raise CommandError("Google did not give lasting access. Please run this again.")

        env = settings.BASE_DIR / ".env"
        text = env.read_text() if env.exists() else ""
        line = f"GOOGLE_REFRESH_TOKEN={token['refresh_token']}"
        text, found = re.subn(r"^GOOGLE_REFRESH_TOKEN=.*$", lambda _: line, text, flags=re.M)
        env.write_text(text if found else f"{text.rstrip()}\n{line}\n")
        env.chmod(0o600)
        try:
            files = scrum.new_files(token["access_token"], timezone.now())
        except HTTPError as error:
            raise CommandError(f"Signed in, but the folder could not be read. {scrum.explain(error)}")
        self.stdout.write(self.style.SUCCESS(f"Connected. {len(files)} new document(s) from the last two weeks are waiting in the folder:"))
        for file in files:
            self.stdout.write(f"  {file['name']}")
        self.stdout.write("Stop GL Desk and start it again to begin.")
