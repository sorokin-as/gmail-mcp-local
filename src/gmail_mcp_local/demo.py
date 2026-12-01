from .auth import ConnectorError
from .inbox import Message, MessageSummary, SearchResult

_MESSAGES = [
    Message(
        id="demo-proof",
        thread_id="demo-thread-proof",
        sender="Alex <alex@example.com>",
        subject="Proof for Friday's print run",
        date="Wed, 18 Nov 2026 09:00:00 +0000",
        unread=True,
        body="The updated proof is ready. Could you confirm the cover text by Thursday at 15:00 UTC?",
        body_format="plain",
        truncated=False,
    ),
    Message(
        id="demo-invoice",
        thread_id="demo-thread-invoice",
        sender="Sam <sam@example.com>",
        subject="November invoice received",
        date="Tue, 17 Nov 2026 14:00:00 +0000",
        unread=False,
        body="Thanks for the November invoice. I have passed it to our accounts team.",
        body_format="plain",
        truncated=False,
    ),
]


class DemoInbox:
    def search(self, query: str, limit: int) -> SearchResult:
        terms = query.casefold().split()
        matches = []
        for message in _MESSAGES:
            text = f"{message.sender} {message.subject} {message.body}".casefold()
            if "is:unread" in terms and not message.unread:
                continue
            if all(term in text for term in terms if term not in {"in:inbox", "is:unread"}):
                matches.append(MessageSummary(**message.model_dump()))
        return SearchResult(messages=matches[:limit], has_more=len(matches) > limit)

    def read(self, message_id: str, max_chars: int) -> Message:
        for message in _MESSAGES:
            if message.id == message_id:
                return message.model_copy(update={
                    "body": message.body[:max_chars],
                    "truncated": len(message.body) > max_chars,
                })
        raise ConnectorError("No demo message has that ID. Use gmail_search to find one.")
