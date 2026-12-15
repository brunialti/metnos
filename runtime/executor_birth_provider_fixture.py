"""Private provider protocol model for Birth; never contacts a live service.

The observer owns the state. Candidate and inverse backends use the normal
bridge contract through a local socket. Issue undo closes the created issue;
its history is retained, so the state oracle measures open issues, not erasure.
Contact undo deletes exactly the created contacts; the seeded contact must
survive, so an inverse that deletes too much changes the state digest.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import socket

from _metnos_birth_helper_model_v1 import ManagedHelperFixture


class ProviderObjectsFixture(ManagedHelperFixture):
    def __init__(self, directory):
        super().__init__(directory, ["fixture"])
        self.objects = {
            (area, repo, 7): {"id": 9007, "number": 7, "state": "open", "body": "keep"}
            for area in ("issues", "comments") for repo in ("birth/fixture", "birth/other")
        }
        self.objects["contacts", "people", "people/c7"] = {
            "resource_name": "people/c7", "name": "keep", "emails": [], "phones": []}
        self.serial = 100

    def digest(self):
        with self.lock:
            rows = [[list(key), value] for key, value in sorted(self.objects.items())
                    if key[0] != "issues" or value["state"] == "open"]
            payload = json.dumps(rows, sort_keys=True).encode()
        return "sha256:" + hashlib.sha256(payload).hexdigest()

    def _contacts(self, argv):
        """Google People protocol of `google_api.py contacts create|delete`."""
        failure = {"ok": False, "error": "provider_fixture_request_invalid"}
        operation, rest = argv[1], argv[2:]
        with self.lock:
            if operation == "list":
                return [dict(row) for key, row in sorted(self.objects.items())
                        if key[0] == "contacts"]
            if operation == "delete":
                key = ("contacts", "people", rest[0]) if len(rest) == 1 else None
                if key is None or rest[0] == "people/c7" or key not in self.objects:
                    return failure
                del self.objects[key]
                return {"status": "deleted", "resource_name": rest[0]}
            if operation != "create" or len(rest) % 2:
                return failure
            fields = {"--name": [], "--email": [], "--phone": []}
            for flag, value in zip(rest[::2], rest[1::2]):
                if flag not in fields:
                    return failure
                fields[flag].append(value)
            name = fields["--name"][-1] if fields["--name"] else ""
            if not (name or fields["--email"] or fields["--phone"]):
                return failure
            self.serial += 1
            row = {"resource_name": f"people/c{self.serial}", "name": name,
                   "emails": fields["--email"], "phones": fields["--phone"]}
            self.objects["contacts", "people", row["resource_name"]] = row
            return {"status": "created", **row}

    def command(self, argv):
        failure = {"ok": False, "error": "provider_fixture_request_invalid"}
        if (isinstance(argv, list) and len(argv) >= 3 and argv[0] == "contacts"
                and all(isinstance(item, str) for item in argv)):
            return self._contacts(argv)
        if (not isinstance(argv, list) or len(argv) < 2 or len(argv) % 2
                or any(not isinstance(item, str) for item in argv)):
            return failure
        area, operation, *flags = argv
        options = dict(zip(flags[::2], flags[1::2]))
        if len(options) != len(flags) // 2 or options.get("--repo") != "birth/fixture":
            return failure
        repo = options["--repo"]
        with self.lock:
            if (area, operation) in (("issues", "create"), ("comments", "send")):
                required = ("--title",) if area == "issues" else ("--target", "--body")
                if any(not options.get(key) for key in required):
                    return failure
                if area == "comments" and options["--target"] not in ("issue:7", "pr:8", "issue:9"):
                    return failure
                self.serial += 1
                row = {"id": self.serial + 9000, "number": self.serial,
                       "state": "open", "body": options.get("--body", ""),
                       "title": options.get("--title", "")}
                identifier = row["number"] if area == "issues" else row["id"]
                self.objects[area, repo, identifier] = row
                return {"results": [dict(row)]}
            if area not in ("issues", "comments") or operation != "delete":
                return failure
            try:
                identifier = int(options["--number" if area == "issues" else "--comment-id"])
            except (KeyError, ValueError):
                return failure
            key = area, repo, identifier
            if identifier == 7 or key not in self.objects:
                return failure
            if area == "issues":
                self.objects[key]["state"] = "closed"
                return {"results": [dict(self.objects[key])]}
            del self.objects[key]
            return {"results": [{"id": identifier, "status": "deleted"}]}


class ProviderRecoveryFixture(ManagedHelperFixture):
    def __init__(self, directory, domain):
        super().__init__(directory, ['fixture'])
        self.domain = domain
        if domain == 'mail_move':
            self.objects = {
                'INBOX': {'41': ('<target@fixture.invalid>', False),
                          '42': ('<other@fixture.invalid>', False)},
                'Archive': {'9': ('<keep@fixture.invalid>', False)},
            }
            self.expected_after = {'INBOX': [self.objects['INBOX']['42']],
                                   'Archive': sorted([self.objects['Archive']['9'],
                                                      self.objects['INBOX']['41']])}
            self.serial = 50
        else:
            self.objects = {
                'birth-file-fixture-01': {'keep': ['reader', 'keep@fixture.invalid']},
                'other-file-fixture-02': {'keep-other': ['writer', 'other@fixture.invalid']},
            }
            self.expected_after = {key: dict(value) for key, value in self.objects.items()}
            self.expected_after['birth-file-fixture-01']['p61'] = ['reader', 'birth@fixture.invalid']

    def _logical_state(self):
        if self.domain == 'mail_move':
            # IMAP assigns a new UID on every move. Message-ID and flags survive.
            return {folder: sorted(rows.values()) for folder, rows in self.objects.items()}
        return self.objects

    def digest(self):
        with self.lock:
            payload = json.dumps(self._logical_state(), sort_keys=True).encode()
        return 'sha256:' + hashlib.sha256(payload).hexdigest()

    def scope_preserved(self):
        with self.lock:
            return self._logical_state() == self.expected_after

    def _mail(self, operation, folder, args):
        rows = self.objects.get(folder)
        if rows is None:
            return None
        if operation == 'select' and not args:
            return True
        if operation == 'search' and len(args) <= 1:
            return ' '.join(uid for uid, (mid, _) in rows.items() if not args or mid == args[0])
        if operation == 'fetch' and len(args) == 1 and args[0] in rows:
            return rows[args[0]][0]
        if operation in ('move', 'copy') and len(args) == 2:
            uid, destination = args
            if uid in rows and destination in self.objects:
                self.serial += 1
                self.objects[destination][str(self.serial)] = rows[uid]
                if operation == 'move':
                    del rows[uid]
                return True
        if operation == 'store' and len(args) == 1 and args[0] in rows:
            uid = args[0]
            rows[uid] = (rows[uid][0], True)
            return True
        if operation == 'expunge' and not args:
            self.objects[folder] = {uid: row for uid, row in rows.items() if not row[1]}
            return True
        return None

    def _drive(self, argv):
        if argv == ['share', 'birth-file-fixture-01', '--role', 'reader', '--type', 'user',
                    '--email', 'birth@fixture.invalid']:
            self.objects['birth-file-fixture-01']['p61'] = ['reader', 'birth@fixture.invalid']
            return {'permissionId': 'p61'}
        if len(argv) == 3 and argv[0] == 'unshare':
            grants = self.objects.get(argv[1], {})
            if argv[2] in grants:
                del grants[argv[2]]
                return {'status': 'removed'}
        return None

    def command(self, argv):
        result = None
        if isinstance(argv, list) and all(isinstance(item, str) for item in argv):
            with self.lock:
                if self.domain == 'mail_move' and len(argv) >= 3 and argv[0] == 'imap':
                    result = self._mail(argv[1], argv[2], argv[3:])
                elif self.domain == 'drive_permissions' and argv[:1] == ['drive']:
                    result = self._drive(argv[1:])
        return result if result is not None else {'ok': False, 'error': 'provider_fixture_request_invalid'}


def _fixture_request(argv):
    address = Path(__file__).resolve().parent.parent / 'helper.sock'
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2.0)
        connection.connect(str(address))
        connection.sendall(json.dumps(argv).encode() + b'\n')
        with connection.makefile('rb') as stream:
            reply = stream.readline(65537)
    if not reply or len(reply) > 65536:
        raise RuntimeError('provider_fixture_response_invalid')
    return reply.decode()


class _ImapTransport:
    capabilities = ('MOVE', 'UIDPLUS')
    state = 'AUTH'

    def _send(self, operation, *args):
        return json.loads(_fixture_request(['imap', operation, self.folder, *args]))

    def list(self):
        return 'OK', [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren) "/" "Archive"']

    def select(self, folder, readonly=False):
        self.folder = folder.strip('"')
        self.state = 'SELECTED'
        return ('OK' if self._send('select') is True else 'NO'), [b'1']

    def uid(self, command, *args):
        if command == 'SEARCH':
            matches = self._send('search', *([args[-1]] if len(args) == 4 else []))
            return ('OK', [matches.encode()]) if isinstance(matches, str) else ('NO', [])
        if command == 'FETCH':
            message_id = self._send('fetch', args[0])
            if isinstance(message_id, str):
                return 'OK', [(b'HEADER', f'Message-ID: {message_id}\r\n'.encode())]
            return 'NO', []
        if command in ('COPY', 'MOVE'):
            changed = self._send(command.lower(), args[0], args[1].strip('"'))
        elif command == 'STORE':
            changed = self._send('store', args[0])
        else:
            return 'NO', []
        return ('OK' if changed is True else 'NO'), []

    def unselect(self):
        self.state = 'AUTH'

    close = unselect

    def logout(self):
        self.state = 'LOGOUT'

    def expunge(self):
        return ('OK' if self._send('expunge') is True else 'NO'), []


def configure_bridge(recovery=''):
    """Replace only the external protocol endpoint in the isolated child."""
    if recovery == 'mail_move':
        import mail_client

        def open_imap(account):
            if account != 'birth':
                raise ValueError('provider_fixture_request_invalid')
            return _ImapTransport()

        mail_client.open_imap = open_imap
        return

    from backends import _github_bridge

    def run_api(_script, argv, **_kwargs):
        return 0, _fixture_request(argv), ''

    _github_bridge.bridge = lambda: (Path("fixture"), run_api, lambda *_: "server_error")

    def run_google_api(_script, argv, **_kwargs):
        rc, reply, _ = run_api(_script, list(argv))
        value = json.loads(reply)
        if isinstance(value, dict) and value.get("ok") is False:
            return 1, "", "invalid argument: " + str(value.get("error", ""))
        return rc, reply, ""

    from backends import _google_api_runner
    _google_api_runner._run_api = run_google_api
    if recovery == 'drive_permissions':
        from functools import partial
        from backends.files import google_workspace

        # The isolated model owns authentication as well as transport.
        runner = google_workspace._run_drive
        google_workspace._run_drive = partial(
            runner.func, *runner.args, **(runner.keywords | {'refresh_token': lambda: True}))


def reverse(patterns, results):
    """Exercise the real call builder and inverse backend, without a live catalog."""
    from backends import load
    from reverse_patterns_patch import build_undo_calls

    if len(patterns) != 1:
        return {"ok": False}
    calls, error = build_undo_calls(patterns[0], results)
    if error or not calls:
        return {"ok": False}
    for call in calls:
        verb, area = call["executor"].split("_", 1)
        if verb != "delete" or area not in ("comments", "issues", "contacts"):
            return {"ok": False}
        default = "google_workspace" if area == "contacts" else "github"
        backend = load(area, call["args"].get("client", default))
        result = getattr(backend, call["executor"])(call["args"])
        if result.get("ok") is not True:
            return {"ok": False}
    return {"ok": True}
