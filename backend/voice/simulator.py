"""Offline ConversationRelay call simulator. Needs no Twilio account, credentials, or tunnel.

It speaks Twilio's documented WebSocket message shapes (setup, prompt, interrupt)
to the relay server's ``/simulator/relay`` route, which only accepts loopback
clients and stores records under the ``simulator`` origin.

    python -m backend.voice.simulator --list
    python -m backend.voice.simulator --scenario full
    python -m backend.voice.simulator --interactive
    python -m backend.voice.simulator --url ws://127.0.0.1:8765/simulator/relay --scenario full

Without ``--url`` it starts a private relay server on 127.0.0.1 (random port) for the
duration of the run. Script lines starting with ``!interrupt`` send an interrupt
message whose text is what the caller heard before talking over the agent.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from websockets.sync.client import connect

SCENARIOS: dict[str, list[str]] = {
    "full": [
        "Hi, this is Jordan, I'm the shift supervisor and I authorize you to send crews. "
        "There's smoke coming from a transformer.",
        "It's at Substation Bravo.",
        "What happens to this report?",
        "I'd say it's critical.",
        "No, the location is wrong. It's Feeder 12.",
        "Yes, that's correct.",
        "No, that's all.",
    ],
    "negated": [
        "A breaker tripped at North Grid, severity high.",
        "No, I do not approve that. The severity is medium.",
        "Yes.",
        "Nothing else.",
    ],
    "interruption": [
        "Transformer fire at Substation Alpha, critical.",
        "!interrupt Here is what I recorded. Location: Substation Alpha.",
        "Yes.",
        "Yes, correct.",
        "No.",
    ],
    "missing_info": [
        "Something is wrong out here, there's a loud humming noise.",
        "I'm not sure where exactly.",
        "Medium I think.",
        "The old pump house cable.",
        "Yes.",
        "No.",
    ],
}


@contextmanager
def private_relay_server(records_dir: Path | None = None):
    """Run the real relay app on 127.0.0.1 with an OS-assigned port, in a background thread."""
    import uvicorn

    from backend.voice.relay_server import create_relay_app
    from backend.voice.records import VoiceRecordStore
    from backend.voice.providers import OfflineMockProvider
    from backend.voice.settings import VoiceSettings, records_dir_from_env

    # A private, loopback-only, offline relay: never the environment's Twilio or public-URL configuration.
    root = Path(records_dir) if records_dir else records_dir_from_env()
    settings = VoiceSettings(
        twilio_auth_token="", public_base_url="", host="127.0.0.1", port=0, voice_provider="mock",
        groq_model="", provider_timeout_seconds=1.0, simulator_enabled=True, records_dir=root,
        stream_delay_seconds=0.0,
    )
    store = VoiceRecordStore(root)
    app = create_relay_app(settings, store=store, provider=OfflineMockProvider())
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("Simulator relay server did not start.")
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"ws://127.0.0.1:{port}/simulator/relay", store
    finally:
        server.should_exit = True
        thread.join(timeout=5)


class Caller:
    def __init__(self, websocket, out=print) -> None:
        self.ws = websocket
        self.out = out
        self.ended = False
        self.handoff: dict | None = None

    def _recv(self, timeout: float | None) -> dict | None:
        try:
            return json.loads(self.ws.recv(timeout=timeout))
        except TimeoutError:
            return None

    def read_reply(self) -> str:
        tokens: list[str] = []
        while True:
            message = self._recv(timeout=10)
            if message is None:
                raise RuntimeError("Timed out waiting for the agent.")
            if message["type"] == "end":
                self._mark_end(message)
                break
            if message["type"] == "text":
                tokens.append(message["token"])
                if message.get("last"):
                    break
        text = "".join(tokens).strip()
        if text:
            self.out(f"AGENT : {text}")
        if not self.ended:  # an end message may follow the goodbye immediately
            trailing = self._recv(timeout=0.3)
            if trailing and trailing["type"] == "end":
                self._mark_end(trailing)
        return text

    def _mark_end(self, message: dict) -> None:
        self.ended = True
        self.handoff = json.loads(message.get("handoffData") or "{}")
        self.out(f"[call ended by agent: {self.handoff}]")

    def send(self, message: dict) -> None:
        self.ws.send(json.dumps(message))

    def setup(self) -> None:
        self.send({
            "type": "setup", "sessionId": f"VX{uuid.uuid4().hex}", "callSid": f"CA{uuid.uuid4().hex}",
            "from": "+15550100123", "to": "+15550100999", "direction": "inbound",
            "callType": "PSTN", "customParameters": {},
        })
        self.read_reply()

    def say(self, line: str) -> None:
        if line.startswith("!interrupt"):
            heard = line[len("!interrupt"):].strip()
            self.out(f"        [caller talks over the agent after hearing: {heard!r}]")
            self.send({"type": "interrupt", "utteranceUntilInterrupt": heard, "durationUntilInterruptMs": 1500})
            return
        self.out(f"CALLER: {line}")
        self.send({"type": "prompt", "voicePrompt": line, "lang": "en-US", "last": True})
        self.read_reply()


def run_script(url: str, lines: list[str], out=print) -> dict | None:
    with connect(url, open_timeout=5) as websocket:
        caller = Caller(websocket, out)
        caller.setup()
        for line in lines:
            if caller.ended:
                break
            caller.say(line)
        return caller.handoff


def run_interactive(url: str) -> None:
    with connect(url, open_timeout=5) as websocket:
        caller = Caller(websocket)
        caller.setup()
        print("(type caller lines; '!interrupt <heard text>' to interrupt; empty line to hang up)")
        while not caller.ended:
            line = input("you> ").strip()
            if not line:
                break
            caller.say(line)


def _summarize(store, handoff: dict | None, out=print) -> None:
    records = store.list_incidents("simulator")
    if not records:
        out("No simulator record was written.")
        return
    record = records[0]
    if handoff and handoff.get("incident_reference") not in (None, record["reference"]):
        out("Warning: newest record does not match this call's reference.")
    latest = record["versions"][-1] if record["versions"] else None
    path = store.root / "simulator" / "incidents" / f"{record['incident_id']}.json"
    out("\n--- stored record (origin=simulator) ---")
    out(f"file          : {path}")
    out(f"reference     : {record['reference']}   status: {record['status']}   caller: {record['call']['caller']}")
    out(f"authority     : {json.dumps({k: v for k, v in record['authority'].items() if k != 'claims_detected'})}")
    out(f"claims logged : {record['authority']['claims_detected']}")
    for version in record["versions"]:
        d = version["details"]
        out(f"version {version['version']}     : {d['location']} | {d['severity']} | {d['affected_asset']} "
            f"| caller_confirmed={version['caller_confirmed']} | hash={version['content_hash'][:12]}")
    if latest:
        out(f"requested     : {latest['details']['caller_requested_actions'] or 'none'} (noted, not authorized)")
    out("approval      : pending human review in the dashboard (Twilio Voice tab)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scenario", default="full", choices=sorted(SCENARIOS))
    parser.add_argument("--interactive", action="store_true")
    parser.add_argument("--list", action="store_true", help="list scenarios and exit")
    parser.add_argument("--url", help="connect to a running relay's /simulator/relay instead of a private one")
    parser.add_argument("--records-dir", type=Path, help="override where simulator records are written")
    args = parser.parse_args(argv)

    if args.list:
        for name, lines in SCENARIOS.items():
            print(f"{name}:")
            for line in lines:
                print(f"    {line}")
        return 0

    if args.url:
        if args.interactive:
            run_interactive(args.url)
        else:
            run_script(args.url, SCENARIOS[args.scenario])
        return 0

    with private_relay_server(args.records_dir) as (url, store):
        print(f"[offline simulator: private relay at {url}; no Twilio account or credentials used]\n")
        if args.interactive:
            run_interactive(url)
            handoff = None
        else:
            handoff = run_script(url, SCENARIOS[args.scenario])
        time.sleep(0.2)  # let the server finalize the record after hang-up
        _summarize(store, handoff)
    return 0


if __name__ == "__main__":
    sys.exit(main())
