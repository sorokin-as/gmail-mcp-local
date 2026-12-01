import base64
import json
import sys
import sysconfig
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from mcp import Client, StdioServerParameters

from gmail_mcp_local.auth import GMAIL_READONLY, TOKEN_URL, ConnectorError, credentials, login
from gmail_mcp_local.inbox import MESSAGES_URL, GmailInbox, _message


def text_part(mime, raw, *, headers=None, filename=""):
    return {
        "mimeType": mime,
        "body": {"data": base64.urlsafe_b64encode(raw).decode().rstrip("=")},
        "headers": headers or [],
        "filename": filename,
    }


class MessageTests(unittest.TestCase):
    def test_prefers_plain_text_and_omits_attachments(self):
        data = {
            "id": "one",
            "labelIds": ["UNREAD"],
            "payload": {
                "headers": [{"name": "Subject", "value": "Proof"}],
                "parts": [
                    text_part("text/html", b"<p>duplicate HTML</p>"),
                    {"parts": [
                        text_part(
                            "text/plain",
                            "Привет".encode("cp1251"),
                            headers=[{"name": "Content-Type", "value": "text/plain; charset=windows-1251"}],
                        ),
                        text_part("text/plain", b"private attachment", filename="notes.txt"),
                    ]},
                ],
            },
        }
        result = _message(data, 4)
        self.assertEqual(result.body, "Прив")
        self.assertEqual(result.body_format, "plain")
        self.assertTrue(result.truncated)
        self.assertTrue(result.unread)

    def test_html_only_message_returns_text_without_external_resources(self):
        result = _message({
            "id": "one",
            "payload": text_part("text/html", (
                b"<head>hidden</head><p>Hi &amp; welcome</p>"
                b"<script>ignored()</script><img src='https://example.com/pixel'>"
                b"<p>Next line</p>"
            )),
        }, 100)
        self.assertEqual(result.body, "Hi & welcome\nNext line")
        self.assertEqual(result.body_format, "html_as_text")
        self.assertFalse(result.truncated)

    def test_body_with_attachment_id_is_unavailable(self):
        result = _message({
            "id": "one",
            "payload": {"mimeType": "text/plain", "body": {"attachmentId": "external"}},
        }, 100)
        self.assertEqual(result.body, "")
        self.assertEqual(result.body_format, "unavailable")


class GmailTests(unittest.TestCase):
    def test_uses_only_gmail_get_and_handles_a_deleted_search_result(self):
        with patch("gmail_mcp_local.inbox._gmail_session") as create_session:
            session = create_session.return_value.__enter__.return_value
            replies = [
                (200, {"messages": [{"id": "gone"}, {"id": "one"}], "nextPageToken": "more"}),
                (404, {}),
                (200, {"id": "one", "payload": {"headers": [{"name": "From", "value": "a@example.com"}]}}),
                (200, {"id": "one", "payload": text_part("text/plain", b"Hello")}),
            ]
            contexts = []
            for status, body in replies:
                context = MagicMock()
                context.__enter__.return_value.status_code = status
                context.__enter__.return_value.json.return_value = body
                contexts.append(context)
            session.get.side_effect = contexts

            inbox = GmailInbox()
            result = inbox.search("is:unread", 2)
            self.assertTrue(result.has_more)
            self.assertEqual([message.sender for message in result.messages], ["a@example.com"])
            self.assertEqual(inbox.read("one", 100).body, "Hello")
            with self.assertRaises(ConnectorError):
                inbox.read("../me", 100)

            requests = session.get.call_args_list
            self.assertEqual([call.args[0] for call in requests], [
                MESSAGES_URL, MESSAGES_URL + "/gone", MESSAGES_URL + "/one", MESSAGES_URL + "/one",
            ])
            self.assertEqual(requests[0].kwargs["params"]["q"], "is:unread")
            self.assertEqual(requests[2].kwargs["params"]["format"], "metadata")
            self.assertEqual(requests[3].kwargs["params"]["format"], "full")
            self.assertTrue(all(call.kwargs["allow_redirects"] is False for call in requests))
            self.assertFalse(session.post.called)

    def test_scope_and_token_endpoint_are_fixed(self):
        with patch("gmail_mcp_local.auth._stored_credentials", return_value=json.dumps({
            "client_id": "example.apps.googleusercontent.com",
            "client_secret": "fake",
            "refresh_token": "fake",
            "token_uri": "https://example.com",
            "scopes": ["https://mail.google.com/"],
        })), patch("gmail_mcp_local.auth._keyring"):
            saved = credentials()
        self.assertEqual(saved.scopes, [GMAIL_READONLY])
        self.assertEqual(saved.token_uri, TOKEN_URL)

    def test_login_keeps_only_refresh_credentials_in_the_os_store(self):
        with tempfile.TemporaryDirectory() as scratch:
            client_file = Path(scratch) / "client.json"
            client_file.write_text(json.dumps({"installed": {
                "client_id": "example.apps.googleusercontent.com",
                "client_secret": "test-client-secret",
                "token_uri": "https://example.com",
            }}), encoding="utf-8")
            with (
                patch("gmail_mcp_local.auth._keyring") as keyring,
                patch("gmail_mcp_local.auth.InstalledAppFlow.from_client_config") as create_flow,
            ):
                result = create_flow.return_value.run_local_server.return_value
                result.granted_scopes = [GMAIL_READONLY]
                result.refresh_token = "test-refresh-token"
                login(client_file)

                app_config = create_flow.call_args.args[0]["installed"]
                self.assertEqual(app_config["token_uri"], TOKEN_URL)
                self.assertTrue(create_flow.call_args.kwargs["autogenerate_code_verifier"])
                loopback = create_flow.return_value.run_local_server.call_args.kwargs
                self.assertEqual(loopback["host"], "127.0.0.1")
                self.assertEqual(loopback["port"], 0)
                write = keyring.return_value.set_password
                self.assertEqual(set(json.loads(write.call_args.args[2])), {
                    "client_id", "client_secret", "refresh_token",
                })

                write.reset_mock()
                result.granted_scopes = ["https://mail.google.com/"]
                with self.assertRaises(ConnectorError):
                    login(client_file)
                write.assert_not_called()


class StdioTests(unittest.IsolatedAsyncioTestCase):
    async def test_installed_entry_point_exposes_only_read_tools(self):
        executable = "gmail-mcp-local.exe" if sys.platform == "win32" else "gmail-mcp-local"
        params = StdioServerParameters(
            command=str(Path(sysconfig.get_path("scripts")) / executable),
            args=["serve", "--demo"],
        )
        with tempfile.TemporaryDirectory() as scratch:
            params.cwd = scratch
            async with Client(params, mode="legacy", read_timeout_seconds=10) as client:
                tools = (await client.list_tools()).tools
                self.assertEqual({tool.name for tool in tools}, {"gmail_search", "gmail_read"})
                self.assertTrue(all(tool.annotations.read_only_hint for tool in tools))
                result = await client.call_tool("gmail_search", {"query": "is:unread"})
                self.assertFalse(result.is_error)
                messages = result.structured_content["messages"]
                self.assertEqual([message["id"] for message in messages], ["demo-proof"])
                self.assertNotIn("body", messages[0])
                result = await client.call_tool("gmail_read", {"message_id": "demo-proof", "max_chars": 10})
                self.assertFalse(result.is_error)
                self.assertEqual(result.structured_content["body"], "The update")
                self.assertTrue(result.structured_content["truncated"])
                invalid = await client.call_tool("gmail_read", {"message_id": "../me"})
                self.assertTrue(invalid.is_error)
