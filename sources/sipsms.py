import hashlib
import re
import ssl
import textwrap
import threading
import uuid
from collections import deque
from time import sleep
from urllib.parse import urlparse

import websocket
from decouple import config

# Compact SIP header names -> full names
_COMPACT = {"f": "from", "t": "to", "i": "call-id", "v": "via", "l": "content-length"}


def _rand():
    return uuid.uuid4().hex[:10]


def _md5(s):
    return hashlib.md5(s.encode()).hexdigest()


class SipSmsSource:
    name = "Text Messages"

    def __init__(self):
        self._url = config("SIP_WS_URL", default="")
        self._user = config("SIP_USER", default="")
        self._pass = config("SIP_PASS", default="")
        self._auth_user = config("SIP_AUTH_USER", default=self._user)
        self._domain = config("SIP_DOMAIN", default=urlparse(self._url).hostname or "")
        self._expires = config("SIP_EXPIRES", default=300, cast=int)
        self._insecure = config("SIP_TLS_INSECURE", default=False, cast=bool)
        self._inbox = deque(maxlen=config("SIP_BACKLOG", default=20, cast=int))

        self._transport = "WSS" if self._url.startswith("wss") else "WS"
        self._host = _rand() + ".invalid"
        self._contact = f"<sip:{self._user}@{self._host};transport=ws>"
        self._call_id = uuid.uuid4().hex
        self._tag = _rand()
        self._cseq = 0
        self._auth_tries = 0
        self._ws = None

        if self._url and self._user:
            threading.Thread(target=self._run, daemon=True).start()
            threading.Thread(target=self._refresh, daemon=True).start()

    # ---- teletype side ----

    def update(self, src_changed=False, ttyc=None):
        if src_changed:
            if not (self._url and self._user):
                return "SIP not configured (set SIP_WS_URL, SIP_USER, SIP_PASS)\n"
            ttyc.print("Send a text message to 40-TELETYPE (408-353-8973)\nWaiting for text messages...\n\n", override=True)

        out = ""
        while self._inbox:
            sender, body = self._inbox.popleft()
            out += f"FROM {sender}:\n{textwrap.fill(body, width=70)}\n\n"
        if not out:
            sleep(1)  # nothing new; don't spin the main loop
        return out

    # ---- SIP side ----

    def _run(self):
        sslopt = {"cert_reqs": ssl.CERT_NONE} if self._insecure else None
        while True:
            self._ws = websocket.WebSocketApp(
                self._url,
                subprotocols=["sip"],
                on_open=lambda ws: self._register(),
                on_message=lambda ws, msg: self._handle(msg),
                on_error=lambda ws, e: print("SIP error:", e),
            )
            self._ws.run_forever(sslopt=sslopt, ping_interval=30)
            self._ws = None
            sleep(10)  # reconnect

    def _refresh(self):
        while True:
            sleep(max(self._expires - 30, 30))
            if self._ws:
                self._register()

    def _send(self, text):
        try:
            self._ws.send(text)
        except Exception as e:
            print("SIP send failed:", e)

    def _register(self, auth=None):
        self._cseq += 1
        aor = f"<sip:{self._user}@{self._domain}>"
        lines = [
            f"REGISTER sip:{self._domain} SIP/2.0",
            f"Via: SIP/2.0/{self._transport} {self._host};branch=z9hG4bK{_rand()};rport",
            "Max-Forwards: 70",
            f"From: {aor};tag={self._tag}",
            f"To: {aor}",
            f"Call-ID: {self._call_id}",
            f"CSeq: {self._cseq} REGISTER",
            f"Contact: {self._contact};expires={self._expires}",
            f"Expires: {self._expires}",
        ]
        if auth:
            lines.append(auth)
        lines += ["Content-Length: 0", "", ""]
        self._send("\r\n".join(lines))

    def _digest(self, header_name, challenge):
        p = dict(
            (k.lower(), v.strip('"'))
            for k, v in re.findall(r'(\w+)=("[^"]*"|[^,\s]+)', challenge)
        )
        uri = f"sip:{self._domain}"
        ha1 = _md5(f"{self._auth_user}:{p.get('realm', '')}:{self._pass}")
        ha2 = _md5(f"REGISTER:{uri}")
        fields = (
            f'username="{self._auth_user}", realm="{p.get("realm", "")}", '
            f'nonce="{p["nonce"]}", uri="{uri}", algorithm=MD5'
        )
        if "auth" in p.get("qop", "").split(","):
            cnonce = _rand()
            resp = _md5(f"{ha1}:{p['nonce']}:00000001:{cnonce}:auth:{ha2}")
            fields += f', qop=auth, nc=00000001, cnonce="{cnonce}"'
        else:
            resp = _md5(f"{ha1}:{p['nonce']}:{ha2}")
        fields += f', response="{resp}"'
        if "opaque" in p:
            fields += f', opaque="{p["opaque"]}"'
        return f"{header_name}: Digest {fields}"

    def _handle(self, raw):
        head, _, body = raw.partition("\r\n\r\n")
        start, *header_lines = head.split("\r\n")
        headers = []  # keep order + duplicates (Via)
        for line in header_lines:
            k, _, v = line.partition(":")
            k = k.strip().lower()
            headers.append((_COMPACT.get(k, k), v.strip()))
        h = dict(reversed(headers))  # first occurrence wins

        if start.startswith("SIP/2.0"):
            code = int(start.split()[1])
            if code in (401, 407) and "REGISTER" in h.get("cseq", ""):
                self._auth_tries += 1
                if self._auth_tries > 3:
                    print("SIP registration failed: bad credentials?")
                    return
                if code == 401:
                    auth = self._digest("Authorization", h["www-authenticate"])
                else:
                    auth = self._digest("Proxy-Authorization", h["proxy-authenticate"])
                self._register(auth)
            elif code == 200 and "REGISTER" in h.get("cseq", ""):
                self._auth_tries = 0
                print("SIP registered")
            elif code >= 300:
                print("SIP response:", start)
            return

        method = start.split()[0]
        if method in ("INVITE", "ACK", "CANCEL"):
            return  # leave calls alone

        # 200 OK to everything else (MESSAGE, OPTIONS, NOTIFY, ...)
        to = h.get("to", "")
        if ";tag=" not in to:
            to += f";tag={_rand()}"
        reply = ["SIP/2.0 200 OK"]
        reply += [f"Via: {v}" for k, v in headers if k == "via"]
        reply += [
            f"From: {h.get('from', '')}",
            f"To: {to}",
            f"Call-ID: {h.get('call-id', '')}",
            f"CSeq: {h.get('cseq', '')}",
            "Content-Length: 0",
            "",
            "",
        ]
        self._send("\r\n".join(reply))

        if method == "MESSAGE" and body.strip():
            frm = h.get("from", "")
            m = re.match(r'\s*"?([^"<]+?)"?\s*<', frm) or re.search(r"sips?:([^@;>]+)", frm)
            sender = m.group(1) if m else "UNKNOWN"
            self._inbox.append((sender, body.strip()))
